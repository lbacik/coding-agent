"""Local git operations: the mirror, the workspace, and the snapshot pushes.

Contract: ``docs/contract/mvp-runtime-contract.md`` §7 (every Attempt
builds its workspace deterministically from the mirror), §10 (the review
snapshot commits the current tree and pushes the branch before either
reviewer starts), §13 (one branch per Attempt, ``agent/<issue>/<n>-<slug>``;
fast-forward only, never force; the remote ref is looked up with
``ls-remote`` and the branch is pushed only when it is absent or behind),
§15 (the recovery comment carries the last persisted Continuation Snapshot
only if its commit is an ancestor of the pushed head),
§16 (a Continuation creates its new branch at the previous head and rebases
it onto the current Base Revision; a deleted previous branch starts from
the Base Revision)
and §18 (author and committer are the id-based noreply address; every
commit carries the ``Attempt: #<issue>/<n>`` trailer; commits are unsigned
and never squashed; no branch is ever deleted; credentials reach git
through a credential helper rather than a remote URL, and every failure
message passes through the redaction registry).

MVP row ids: C-WSP-1, L3-DEL-19, L3-DEL-20, L3-ERR-9, L3-ERR-10, P-CMD-2,
L3-ERR-11, REC-INT-5, P-HND-1, P-HND-2, P-HND-3, P-HND-4.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from coding_agent.http_url import is_http_redirect, redirect_destination
from coding_agent.inputs.profile import (
    GITHUB_PROFILE,
    CodeHostProfile,
)
from coding_agent.inputs.profile import (
    WORKFLOWS_PATH_PREFIX as WORKFLOWS_PATH_PREFIX,  # noqa: PLC0414 -- re-exported; tests assert runtime.git.WORKFLOWS_PATH_PREFIX
)
from coding_agent.inputs.profile import (
    WORKFLOWS_PATH_ROOT as WORKFLOWS_PATH_ROOT,  # noqa: PLC0414 -- re-exported; tests assert runtime.git.WORKFLOWS_PATH_ROOT
)
from coding_agent.runtime.redaction import (
    GitCredentialHelper,
    Redactable,
    registry_from,
)


class GitFailure(Exception):
    """A git operation exited non-zero. The message has every registered
    secret replaced through the redaction registry, so it is safe to print
    or log."""


class GitTimeout(GitFailure):
    """A git operation exceeded the caller's time bound (§12 shutdown grace).

    Instances raised in this module pass through the redaction registry;
    callers raising it themselves (the shutdown wrappers in
    ``step_recovery``) use fixed messages carrying no secret. Callers
    settling a push during shutdown treat this apart from an ordinary
    failure: the write's outcome is unknown, so the intent stays open
    for the next start to determine whether it landed.
    """


def _command_args(args: Sequence[str], helper: GitCredentialHelper | None) -> list[str]:
    """The argv for a git command: the helper config first (§18).

    Authentication rides on ``-c credential.helper=...``, never in the
    remote URL, so neither the argv, the logs nor ``.git/config`` ever
    carry the token.
    """
    command = list(args)
    if helper is not None:
        command[1:1] = helper.config_args()
    return command


_CURL_TRACE = re.compile(r"^\d\d:\d\d:\d\d\.\d+\s+http\.c:\d+\s+(.*)$")
_HTTP_STATUS = re.compile(r"HTTP/\S+ (\d{3})(?:\s|$)")


def _http_git_diagnostic(stderr: str, remote: str) -> tuple[str | None, str]:
    """Keep the curl trace private and extract the last response's redirect."""
    status = 0
    location = ""
    diagnostics = []
    for line in stderr.split("\n"):
        trace = _CURL_TRACE.match(line)
        if trace is None:
            diagnostics.append(line)
            continue
        header = trace[1].removeprefix("<= Recv header: ")
        if header == trace[1]:
            continue
        response = _HTTP_STATUS.match(header)
        if response is not None:
            status = int(response[1])
            location = ""
        elif header.lower().startswith("location:"):
            location = header.partition(":")[2].strip()
    if is_http_redirect(status, location):
        return redirect_destination(location, remote), ""
    return None, "\n".join(diagnostics)


def _run(
    args: list[str],
    *,
    cwd: Path | None = None,
    redact: Redactable = None,
    helper: GitCredentialHelper | None = None,
    timeout: float | None = None,
) -> str:
    command = _command_args(args, helper)
    registry = registry_from(redact)
    http_remote = helper.http_remote if helper is not None else None
    env = None
    if http_remote is not None:
        command[1:1] = ["-c", "http.followRedirects=false"]
        # Git's ordinary errors omit Location with redirects disabled. Read
        # headers from captured stderr so no trace is written to a log or file.
        env = dict(
            os.environ, GIT_TRACE_CURL="2", GIT_TRACE_CURL_NO_DATA="1", GIT_TRACE_REDACT="1"
        )
        # A URL-specific setting takes precedence over the generic setting.
        # Separate key and value so an '=' in the remote path stays in the key.
        try:
            config_index = int(env.get("GIT_CONFIG_COUNT") or "0")
        except ValueError:
            raise GitFailure("invalid GIT_CONFIG_COUNT for Git transport") from None
        env[f"GIT_CONFIG_KEY_{config_index}"] = f"http.{http_remote}.followRedirects"
        env[f"GIT_CONFIG_VALUE_{config_index}"] = "false"
        env["GIT_CONFIG_COUNT"] = str(config_index + 1)
    errors = "replace" if http_remote is not None else None
    if timeout is None:
        try:
            result = subprocess.run(
                command,
                cwd=cwd,
                capture_output=True,
                text=True,
                check=False,
                env=env,
                errors=errors,
            )
        except OSError as exc:
            message = registry.redact(f"{' '.join(command)!r} could not be executed: {exc}")
            raise GitFailure(message) from exc
        stdout = result.stdout
        stderr = result.stderr
        returncode = result.returncode
    else:
        try:
            process = subprocess.Popen(
                command,
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                errors=errors,
                start_new_session=True,
            )
        except OSError as exc:
            message = registry.redact(f"{' '.join(command)!r} could not be executed: {exc}")
            raise GitFailure(message) from exc
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Kill the whole process group (git plus any transport child
            # holding the pipes), then reap only the leader: a second
            # ``communicate`` could re-block until every pipe writer
            # exits, which is exactly the hang the bound exists to cut.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                try:
                    process.kill()
                except OSError:
                    pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            message = registry.redact(
                f"{' '.join(command)!r} timed out after {timeout} seconds"
            )
            raise GitTimeout(message) from None
        returncode = process.returncode
    if http_remote is not None:
        destination, stderr = _http_git_diagnostic(stderr, http_remote)
        if destination is not None:
            raise GitFailure(
                registry.redact(f"Git remote redirected to {destination}; redirect refused")
            )
    if returncode != 0:
        detail = (stderr or stdout).strip()
        message = registry.redact(f"{' '.join(command)!r} failed: {detail}")
        raise GitFailure(message)
    return stdout.strip()


def _upstream_default_branch(
    remote_url: str,
    *,
    redact: Redactable = None,
    helper: GitCredentialHelper | None = None,
) -> str:
    """Return the upstream's current default branch name.

    `git remote update --prune` does not move a mirror's ``HEAD`` on older
    git versions, so the mirror's ``HEAD`` is synced explicitly from
    ``git ls-remote --symref <remote_url> HEAD`` instead of relying on the
    refresh to do it.
    """
    output = _run(
        ["git", "ls-remote", "--symref", remote_url, "HEAD"],
        redact=redact,
        helper=helper,
    )
    for line in output.splitlines():
        if line.startswith("ref:"):
            rest = line[len("ref:") :].strip()
            target = rest.split()[0] if rest else ""
            if target.startswith("refs/heads/"):
                branch = target.removeprefix("refs/heads/")
                if branch:
                    return branch
    message = "'git ls-remote --symref <remote> HEAD' could not determine the upstream HEAD"
    if output:
        message += f": {output!r}"
    raise GitFailure(registry_from(redact).redact(message))


def ensure_mirror(
    mirror_dir: Path,
    remote_url: str,
    *,
    redact: Redactable = None,
    helper: GitCredentialHelper | None = None,
) -> None:
    """A local mirror of the Target Repository: `git clone --mirror` on
    first use, `git remote update --prune` (never a re-clone) once one is
    already there."""
    if (mirror_dir / "HEAD").exists():
        _run(
            ["git", "remote", "update", "--prune"],
            cwd=mirror_dir,
            redact=redact,
            helper=helper,
        )
        branch = _upstream_default_branch(remote_url, redact=redact, helper=helper)
        _run(["git", "symbolic-ref", "HEAD", f"refs/heads/{branch}"], cwd=mirror_dir)
        return
    mirror_dir.parent.mkdir(parents=True, exist_ok=True)
    _run(
        ["git", "clone", "--mirror", remote_url, str(mirror_dir)],
        redact=redact,
        helper=helper,
    )


@dataclass(frozen=True)
class Workspace:
    path: Path
    base_branch: str
    base_revision: str


def checkout_workspace(
    mirror_dir: Path,
    workspace_dir: Path,
    *,
    origin_url: str | None = None,
    branch: str | None = None,
) -> Workspace:
    """A fresh checkout from the mirror, at the mirror's current default
    branch head — the Base Revision.

    Contract: ``docs/contract/mvp-runtime-contract.md`` §7 (the Project
    Profile is read at the Base Revision of the configured base branch;
    nothing assumes ``main``).

    MVP row ids: P-CMD-2.

    Where ``branch`` names the Workflow Configuration's ``target.base_branch``,
    the workspace is checked out at that branch's head instead, so the Base
    Revision ``readiness`` resolves and the profile it pins come from the
    configured branch. ``None`` keeps the mirror's default branch.

    The mirror is only a local cache. When a canonical Target Repository URL
    is supplied, retain it as the workspace's ``origin`` so ordinary Git
    commands do not accidentally operate on the cache.
    """
    if branch is not None:
        base_branch = branch
    else:
        head_ref = _run(["git", "symbolic-ref", "HEAD"], cwd=mirror_dir)
        base_branch = head_ref.removeprefix("refs/heads/")

    if workspace_dir.exists():
        shutil.rmtree(workspace_dir)
    workspace_dir.parent.mkdir(parents=True, exist_ok=True)

    _run(["git", "clone", "--branch", base_branch, "--", str(mirror_dir), str(workspace_dir)])
    if origin_url is not None:
        _run(["git", "remote", "set-url", "origin", origin_url], cwd=workspace_dir)
    base_revision = _run(["git", "rev-parse", "HEAD"], cwd=workspace_dir)
    return Workspace(path=workspace_dir, base_branch=base_branch, base_revision=base_revision)


def has_uncommitted_changes(workspace: Workspace) -> bool:
    """`L3-IMP-10`: the workspace was checked out clean at the Base
    Revision, so any uncommitted change in the tree now *is* the diff from
    it — no need to diff by sha."""
    return bool(_run(["git", "status", "--porcelain"], cwd=workspace.path))


def tree_differs_from_base(workspace_path: Path, base_revision: str | None) -> bool:
    """Whether the working tree differs from the Base Revision (the candidate diff).

    Contract: ``docs/contract/mvp-runtime-contract.md`` §9 (a candidate
    diff decides ``verified completion`` against ``already satisfied``, and
    whether a claim without a completed review is returned) and §10 (the
    review snapshot commits the tree, so ``HEAD`` moves off the Base
    Revision while the candidate diff stays). The diff is measured against
    ``base_revision``, not ``HEAD``: tracked changes, committed or not,
    through ``git diff --quiet <base>``, plus any untracked, non-ignored
    file. Without a Base Revision the uncommitted changes are the diff,
    which is right only until the first commit. An unreadable tree state
    never reports a clean tree: it assumes a candidate diff, so an unknown
    state cannot become ``already satisfied``.

    MVP row ids: P-DEL-3, L3-IMP-10.
    """
    try:
        if not base_revision:
            return bool(_run(["git", "status", "--porcelain"], cwd=workspace_path))
        tracked = subprocess.run(
            ["git", "diff", "--quiet", base_revision, "--"],
            cwd=workspace_path,
            capture_output=True,
            text=True,
            check=False,
        )
        if tracked.returncode != 0:
            # 1 is a tracked difference; anything else is an unreadable state.
            return True
        untracked = _run(
            ["git", "ls-files", "--others", "--exclude-standard"], cwd=workspace_path
        )
        return bool(untracked)
    except (GitFailure, OSError):
        return True


def commit_list_since_base(workspace_path: Path, base_revision: str, commit_sha: str) -> str:
    """The oneline commit list between the Base Revision and ``commit_sha``.

    Contract: ``docs/contract/mvp-runtime-contract.md`` §8 (a Sub-agent's
    ``read_change`` carries the change itself: the commit list computed
    at call time against the Base Revision, so no Sub-agent has to
    reconstruct the change from the tree alone).

    MVP row ids: C-REV-1, L3-REV-2.

    Runs ``git log <base>..<commit> --oneline`` in the workspace. Returns
    ``""`` where the reviewed commit adds no commit on top of the base.
    Raises :class:`GitFailure` where the range cannot be read.
    """
    return _run(
        ["git", "log", f"{base_revision}..{commit_sha}", "--oneline", "--"],
        cwd=workspace_path,
    )


def diff_since_base(workspace_path: Path, base_revision: str, commit_sha: str) -> str:
    """The unified diff between the Base Revision and ``commit_sha``.

    Contract: ``docs/contract/mvp-runtime-contract.md`` §8 (a Sub-agent's
    ``read_change`` carries the diff computed at call time against the
    Base Revision; the caller bounds it inline and keeps the full text behind
    a range-readable artifact).

    MVP row ids: C-REV-1, L3-REV-2.

    Runs ``git diff <base>...<commit>`` in the workspace. Returns ``""``
    where the reviewed tree matches the base. Raises :class:`GitFailure`
    where the range cannot be read.
    """
    return _run(
        ["git", "diff", f"{base_revision}...{commit_sha}", "--"],
        cwd=workspace_path,
    )


def worktree_diff_since_base(workspace_path: Path, base_revision: str) -> str:
    """The unified diff of the working tree against the Base Revision.

    Contract: ``docs/contract/mvp-runtime-contract.md`` §8 (a Sub-agent's
    ``read_change`` reviews exactly what the Delivery Snapshot would commit).

    ``git diff <base> --`` covers every tracked change in the working tree,
    staged or not, against the Base Revision. Untracked files — which the
    Delivery Snapshot's ``git add -A`` would commit — are appended as new-file
    sections, listed with ``--exclude-standard`` so the Delivery Snapshot's
    exclusions (gitignored paths) stay excluded here too. Returns ``""``
    where the working tree matches the base. Raises :class:`GitFailure`
    where the range cannot be read.
    """
    tracked = _run(
        ["git", "diff", base_revision, "--"],
        cwd=workspace_path,
    )
    untracked = _run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=workspace_path
    )
    sections: list[str] = [tracked] if tracked.strip() else []
    for raw_path in sorted(part for part in untracked.split("\0") if part):
        relpath = Path(raw_path).as_posix()
        header = (
            f"diff --git a/{relpath} b/{relpath}\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            f"+++ b/{relpath}"
        )
        try:
            content = (workspace_path / raw_path).read_bytes()
        except OSError:
            sections.append(f"{header}\n(unreadable file, content not shown)")
            continue
        if b"\0" in content:
            sections.append(f"{header}\n(binary file, content not shown)")
            continue
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            sections.append(f"{header}\n(binary file, content not shown)")
            continue
        lines = text.splitlines()
        hunks = "\n".join(f"+{line}" for line in lines)
        if hunks:
            sections.append(f"{header}\n@@ -0,0 +1,{len(lines)} @@\n{hunks}")
        else:
            sections.append(f"{header}\n@@ -0,0 +0,0 @@")
    return "\n".join(sections)


def candidate_diff_signature(workspace: Workspace) -> str:
    """Return a stable digest of the candidate tree relative to its Base Revision.

    Git's ordinary diff omits untracked files, so status and the content of
    every untracked file are included beside the binary diff. The digest is a
    reference for a Run Ledger progress event, not a replacement for the
    Delivery Snapshot.
    """
    status = _run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=workspace.path)
    diff = _run(["git", "diff", "--binary", workspace.base_revision], cwd=workspace.path)
    untracked = _run(["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=workspace.path)
    untracked_content: list[bytes] = []
    for raw_path in untracked.split("\0"):
        if not raw_path:
            continue
        path = workspace.path / raw_path
        try:
            untracked_content.append(raw_path.encode("utf-8") + b"\0" + path.read_bytes())
        except OSError:
            untracked_content.append(raw_path.encode("utf-8") + b"\0<unreadable>")
    return hashlib.sha256(
        status.encode("utf-8")
        + b"\0"
        + diff.encode("utf-8")
        + b"\0"
        + b"\0".join(untracked_content)
    ).hexdigest()


def create_attempt_branch(workspace: Workspace, branch_name: str) -> None:
    """`agent/<issue>/<n>-<slug>` (`L3-DEL-19`), created locally before the
    Delivery Snapshot is committed onto it."""
    _run(["git", "checkout", "-q", "-b", branch_name], cwd=workspace.path)


def commit_delivery_snapshot(
    workspace: Workspace, *, message: str, author_name: str, author_email: str
) -> str:
    """Stages every change and commits it as the Delivery Snapshot under
    the given identity, for both author and committer. Callers check
    `has_uncommitted_changes` first (`L3-IMP-10`) — this always commits.

    Contract: ``docs/contract/mvp-runtime-contract.md`` §18 (author and
    committer are the id-based noreply address; the ``Attempt:
    #<issue>/<n>`` trailer is present; unsigned and never squashed).

    MVP row ids: L3-DEL-20.
    """
    _run(["git", "add", "-A"], cwd=workspace.path)
    _run(
        [
            "git",
            "-c",
            f"user.name={author_name}",
            "-c",
            f"user.email={author_email}",
            "commit",
            "-q",
            "--no-gpg-sign",
            "-m",
            message,
        ],
        cwd=workspace.path,
    )
    return _run(["git", "rev-parse", "HEAD"], cwd=workspace.path)


def _status_paths(status_output: str) -> list[str]:
    """Parse ``git status --porcelain`` output into repository-relative paths."""
    paths: list[str] = []
    for line in status_output.splitlines():
        if not line.strip():
            continue
        rest = line[3:] if len(line) > 3 else line.strip()
        # Handle rename/copy entries of the form ``old -> new``.
        for part in rest.split(" -> "):
            candidate = part.strip().strip('"')
            if candidate:
                paths.append(candidate)
    return paths


def _is_workflows_path(path: str, *, profile: CodeHostProfile = GITHUB_PROFILE) -> bool:
    """Whether ``path`` is the workflows directory or a file under it (§13)."""
    return profile.is_workflows_path(path)


def tree_touches_workflows_path(
    workspace_path: Path, *, profile: CodeHostProfile = GITHUB_PROFILE
) -> bool:
    """Whether the working tree touches ``.github/workflows/`` (§13, L3-ERR-9).

    Classified by write kind and target path, never by error string: the
    caller refuses the push itself where this is true. Covers staged,
    unstaged and untracked entries via ``git status --porcelain`` with
    ``--untracked-files=all`` so a wholly untracked ``.github/`` directory
    (reported as ``?? .github/`` in the default collapsed form) is still
    seen as the individual ``.github/workflows/`` file it contains.

    MVP row ids: L3-ERR-9.
    """
    output = _run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=workspace_path,
    )
    return any(_is_workflows_path(path, profile=profile) for path in _status_paths(output))


def commit_touches_workflows_path(
    workspace_path: Path, revision: str = "HEAD", *, profile: CodeHostProfile = GITHUB_PROFILE
) -> bool:
    """Whether ``revision`` touches ``.github/workflows/`` (§13, L3-ERR-9)."""
    output = _run(
        ["git", "show", "--name-only", "--pretty=format:", revision],
        cwd=workspace_path,
    )
    return any(
        _is_workflows_path(line.strip(), profile=profile)
        for line in output.splitlines()
        if line.strip()
    )


def local_branch_exists(workspace_path: Path, branch_name: str) -> bool:
    """Whether ``branch_name`` already exists in the workspace repository."""
    result = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
        cwd=workspace_path,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def ensure_attempt_branch(workspace: Workspace, branch_name: str) -> None:
    """Check out ``branch_name``, creating it where it does not yet exist.

    Contract §13 and §18 (one branch per Attempt, never deleted, never
    force-moved): this only moves ``HEAD`` onto the Attempt's own branch and
    never deletes a branch.
    """
    if current_branch(workspace.path) == branch_name:
        return
    if local_branch_exists(workspace.path, branch_name):
        _run(["git", "checkout", "-q", branch_name], cwd=workspace.path)
        return
    _run(["git", "checkout", "-q", "-b", branch_name], cwd=workspace.path)


def checkout_base_revision_worktree(workspace: Workspace, worktree_dir: Path) -> Path:
    """A throwaway `git worktree`, detached at `workspace.base_revision`, added
    into `workspace`'s own repository rather than a second full clone (issue
    #36): the Base Revision commit is already there, since `workspace` was
    cloned by branch rather than shallow. Callers pair this with
    `remove_worktree` once the comparison is done."""
    if worktree_dir.exists():
        shutil.rmtree(worktree_dir)
    worktree_dir.parent.mkdir(parents=True, exist_ok=True)
    _run(
        ["git", "worktree", "add", "--detach", str(worktree_dir), workspace.base_revision],
        cwd=workspace.path,
    )
    return worktree_dir


def remove_worktree(workspace: Workspace, worktree_dir: Path) -> None:
    """Discards a worktree `checkout_base_revision_worktree` added, freeing
    `workspace`'s repository of it."""
    _run(["git", "worktree", "remove", "--force", str(worktree_dir)], cwd=workspace.path)


def push_branch(
    workspace: Workspace,
    remote_url: str,
    branch_name: str,
    *,
    redact: Redactable = None,
    helper: GitCredentialHelper | None = None,
) -> None:
    """Pushes the workspace's current `HEAD` to `branch_name` on
    `remote_url` directly — the same explicit-URL push `ensure_mirror` uses,
    since the workspace was cloned from the local mirror rather than from
    the remote.

    Contract: ``docs/contract/mvp-runtime-contract.md`` §13 (fast-forward
    only, never force) and §18 (no branch is ever deleted; the credential
    rides on the helper, never in the remote URL).

    MVP row ids: L3-DEL-19, L3-ERR-11.

    Fast-forward only: no ``--force``, ``--force-with-lease`` or delete
    flag is ever passed, and the capability is never held.
    """
    _run(
        [
            "git",
            "push",
            "-q",
            remote_url,
            f"HEAD:refs/heads/{branch_name}",
        ],
        cwd=workspace.path,
        redact=redact,
        helper=helper,
    )


def remote_ref_sha(
    remote_url: str,
    branch_name: str,
    *,
    redact: Redactable = None,
    helper: GitCredentialHelper | None = None,
    timeout: float | None = None,
) -> str | None:
    """Return the remote sha of ``branch_name``, or ``None`` where absent (§13).

    Looks the remote ref up with ``ls-remote`` (step 3 of the write
    sequence) so the caller pushes only when it is absent or behind. A
    missing ref is ``None``; a transport failure raises :class:`GitFailure`
    with every registered secret replaced through the registry (§18,
    L3-ERR-11).
    """
    output = _run(
        [
            "git",
            "ls-remote",
            remote_url,
            f"refs/heads/{branch_name}",
        ],
        redact=redact,
        helper=helper,
        timeout=timeout,
    )
    if not output:
        return None
    first = output.splitlines()[0].split()[0]
    return first or None


def remote_branch_exists(
    remote_url: str,
    branch_name: str,
    *,
    redact: Redactable = None,
    helper: GitCredentialHelper | None = None,
) -> bool:
    """Return whether ``branch_name`` already exists on ``remote_url``.

    ``git ls-remote`` reports a missing ref as empty output, separately
    from a transport failure, allowing delivery to preserve an existing
    attempt branch without treating the collision as a failed push.
    """
    return remote_ref_sha(remote_url, branch_name, redact=redact, helper=helper) is not None


def attempt_branch_sha(workspace_path: Path, branch_name: str) -> str | None:
    """Return the local sha of ``branch_name``, or ``None`` where absent (§17).

    Contract: ``docs/contract/mvp-runtime-contract.md`` §17 (recovery
    preserves pushed local commits). Reads the branch ref directly, without
    touching the checkout, so the interrupted finalization can push commits
    that live on the Attempt branch while the dirty tree stays uncommitted.

    MVP row ids: REC-SIG-1, REC-INT-1.
    """
    result = subprocess.run(
        ["git", "rev-parse", "--verify", f"refs/heads/{branch_name}"],
        cwd=workspace_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha or None


def push_ref(
    workspace_path: Path,
    remote_url: str,
    local_sha: str,
    branch_name: str,
    *,
    redact: Redactable = None,
    helper: GitCredentialHelper | None = None,
    timeout: float | None = None,
) -> None:
    """Push one local sha to the Attempt branch without touching the checkout.

    Contract: ``docs/contract/mvp-runtime-contract.md`` §13 (fast-forward
    only, never force) and §17 (unpushed local commits are pushed
    fast-forward; a foreign remote head means no push). The explicit
    ``<sha>:refs/heads/<branch>`` refspec pushes exactly ``local_sha``: the
    dirty tree is never committed, and the receiver still rejects a
    non-fast-forward update because no force flag is ever passed.

    MVP row ids: P-REC-4, REC-SIG-1, REC-INT-1, REC-INT-3.
    """
    _run(
        ["git", "push", "-q", remote_url, f"{local_sha}:refs/heads/{branch_name}"],
        cwd=workspace_path,
        redact=redact,
        helper=helper,
        timeout=timeout,
    )


def fetch_revision(
    workspace_path: Path,
    remote_url: str,
    revision: str,
    *,
    redact: Redactable = None,
    helper: GitCredentialHelper | None = None,
) -> None:
    """Fetch one revision from the remote into the workspace (§8).

    Fetches the exact revision (a full SHA the remote serves) so the later
    checkout never depends on a ref that moved after verification. A missing
    revision or a transport failure raises :class:`GitFailure` with every
    registered secret replaced through the registry.
    """
    _run(
        ["git", "fetch", remote_url, revision],
        cwd=workspace_path,
        redact=redact,
        helper=helper,
    )


def checkout_revision(
    workspace_path: Path,
    revision: str,
) -> None:
    """Check the workspace out exactly at ``revision`` (§7.1).

    Detached-HEAD checkout plus a clean, so an Attempt whose base-branch
    tip advanced after Claim still starts from its pinned Base Revision.
    Raises :class:`GitFailure` where the checkout cannot be completed.
    """
    _run(["git", "checkout", "-q", revision], cwd=workspace_path)
    _run(["git", "clean", "-q", "-fdx"], cwd=workspace_path)


def checkout_branch_at(
    workspace_path: Path,
    branch: str,
    revision: str,
) -> None:
    """Open a local Attempt branch at the verified work commit (§8).

    Creates (or moves, where the name already exists locally) the branch at
    ``revision`` and cleans the tree, so the Continuation opens exactly where
    the published round ended. Local only: nothing is pushed. Raises
    :class:`GitFailure` where the checkout cannot be completed.
    """
    _run(["git", "checkout", "-q", "-B", branch, revision], cwd=workspace_path)
    _run(["git", "clean", "-q", "-fdx"], cwd=workspace_path)


def is_ancestor(
    workspace_path: Path,
    ancestor_sha: str,
    descendant_sha: str,
    *,
    redact: Redactable = None,
) -> bool:
    """Whether ``ancestor_sha`` is an ancestor of ``descendant_sha`` (§15).

    Contract: ``docs/contract/mvp-runtime-contract.md`` §15 (at recovery the
    comment carries the last persisted Continuation Snapshot only if its
    commit is an ancestor of the pushed head; otherwise it carries none).

    MVP row ids: REC-INT-5.

    A ``merge-base --is-ancestor`` exit of 1 is a plain ``False``; any other
    failure raises :class:`GitFailure`, and the caller degrades to no
    snapshot rather than failing recovery.
    """
    registry = registry_from(redact)
    try:
        result = subprocess.run(
            ["git", "merge-base", "--is-ancestor", ancestor_sha, descendant_sha],
            cwd=workspace_path,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        message = registry.redact(f"'git merge-base --is-ancestor' failed: {exc}")
        raise GitFailure(message) from exc
    if result.returncode in (0, 1):
        return result.returncode == 0
    detail = (result.stderr or result.stdout).strip()
    message = registry.redact(f"'git merge-base --is-ancestor' failed: {detail}")
    raise GitFailure(message)


def rebuild_workspace(workspace_path: Path, *, ref: str) -> None:
    """Rebuild a workspace deterministically from the local mirror's history.

    Contract: ``docs/contract/mvp-runtime-contract.md`` §7 (every Attempt
    builds its workspace deterministically: ``reset --hard`` to its start
    commit, then ``clean -fdx``).

    MVP row ids: C-WSP-1.
    """
    _run(["git", "reset", "-q", "--hard", ref], cwd=workspace_path)
    _run(["git", "clean", "-q", "-fdx"], cwd=workspace_path)


def head_revision(workspace_path: Path) -> str:
    """Return the workspace's current ``HEAD`` sha (the Base Revision at
    `readiness` time, before any Attempt commit exists)."""
    return _run(["git", "rev-parse", "HEAD"], cwd=workspace_path)


def current_branch(workspace_path: Path) -> str:
    """Return the workspace's current branch name, or ``HEAD`` when detached."""
    return _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=workspace_path)


def head_branch(workspace_path: Path) -> str | None:
    """The branch ``HEAD`` points at, or ``None`` where detached.

    The Ref Guard's (a): the name without the ``refs/heads/`` prefix, so the
    guard can compare and restore it with ref plumbing only.
    """
    result = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "HEAD"],
        cwd=workspace_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    ref = result.stdout.strip()
    if ref.startswith("refs/heads/"):
        branch = ref.removeprefix("refs/heads/")
        return branch or None
    return None


def update_branch_ref(
    workspace_path: Path, branch: str, sha: str | None
) -> None:
    """Move ``refs/heads/<branch>`` to ``sha`` with plumbing only.

    Deletes the ref where ``sha`` is ``None``. Never touches the working tree
    or the index. Raises :class:`GitFailure` where the ref cannot be moved.
    """
    if sha is None:
        _run(["git", "update-ref", "-d", f"refs/heads/{branch}"], cwd=workspace_path)
    else:
        _run(
            ["git", "update-ref", f"refs/heads/{branch}", sha],
            cwd=workspace_path,
        )


def point_head_at_branch(workspace_path: Path, branch: str) -> None:
    """Point ``HEAD`` at ``refs/heads/<branch>`` with plumbing only.

    Never touches the working tree or the index. Raises :class:`GitFailure`
    where ``HEAD`` cannot be pointed.
    """
    _run(["git", "symbolic-ref", "HEAD", f"refs/heads/{branch}"], cwd=workspace_path)


def restore_attempt_refs(
    workspace_path: Path, *, branch: str, sha: str | None
) -> None:
    """Point the Attempt branch ref and ``HEAD`` back, with plumbing only.

    ``git update-ref`` moves ``refs/heads/<branch>`` to ``sha`` (deleting the
    ref where ``sha`` is ``None``); ``git symbolic-ref`` points ``HEAD`` back
    at the branch. Neither touches the working tree or the index: tree changes
    a guarded call made belong to the Execution Footprint, never to the guard.
    Raises :class:`GitFailure` where the restore cannot be completed.
    """
    update_branch_ref(workspace_path, branch, sha)
    point_head_at_branch(workspace_path, branch)


def restore_detached_head(workspace_path: Path, *, sha: str) -> None:
    """Point a detached ``HEAD`` back at ``sha``, with plumbing only.

    Used only where the guard recorded a detached ``HEAD`` before the call —
    the runtime never leaves an Attempt detached, so this is the guard's
    fallback rather than its path. Like :func:`restore_attempt_refs` it never
    touches the working tree or the index.
    """
    _run(["git", "update-ref", "HEAD", sha], cwd=workspace_path)


def target_repository_url(
    owner: str, repo: str, *, profile: CodeHostProfile = GITHUB_PROFILE
) -> str:
    """The canonical credential-free URL for the Target Repository (§18).

    The only remote URL the Worker ever builds (L3-ERR-11): today's host
    profile renders it. Git authenticates through a
    :class:`GitCredentialHelper`, never through a token embedded in the
    URL, so no log, no ``.git/config`` and no failure message ever carries
    the token.
    """
    return profile.repository_url(owner, repo)


def read_file_at_revision(workspace_path: Path, revision: str, relpath: str) -> str | None:
    """Read ``relpath`` as committed at ``revision``, never from the working
    tree.

    Contract: ``docs/contract/mvp-runtime-contract.md`` §7 (the Project
    Profile is read at the Base Revision and pinned as the Validation
    Contract: an edit to the profile on the Attempt's branch never changes
    the pinned contract).

    Returns ``None`` where the path does not exist at that revision. Only
    the working-tree read is avoided — no prose file is consulted here.
    """
    try:
        return _run(["git", "show", f"{revision}:{relpath}"], cwd=workspace_path)
    except GitFailure as exc:
        message = str(exc)
        if "does not exist" in message or "exists on disk, but not in" in message:
            return None
        raise


def create_branch_at(
    workspace_path: Path,
    branch_name: str,
    sha: str,
) -> None:
    """Create ``branch_name`` at ``sha`` and check it out (§16, P-HND-1).

    Contract: ``docs/contract/mvp-runtime-contract.md`` §16 (the new
    Attempt runs on its own new branch, created at the previous head).

    MVP row ids: P-HND-1.
    """
    _run(["git", "checkout", "-q", "-b", branch_name, sha], cwd=workspace_path)


def abort_rebase(workspace_path: Path) -> None:
    """Best-effort ``git rebase --abort`` after a failed Continuation rebase."""
    try:
        _run(["git", "rebase", "--abort"], cwd=workspace_path)
    except GitFailure:
        pass


def rebase_onto(workspace_path: Path, upstream: str) -> None:
    """Rebase the checked-out branch onto ``upstream`` (§16, P-HND-1).

    Contract: ``docs/contract/mvp-runtime-contract.md`` §16 (the new
    branch is rebased onto the current Base Revision during
    ``readiness``). A failure aborts the rebase before raising, so the
    workspace is left on the new branch at the previous head and the
    caller ends the Attempt ``failed`` / ``continuation-conflict``
    (P-HND-2).

    MVP row ids: P-HND-1, P-HND-2.
    """
    try:
        _run(["git", "rebase", "-q", upstream], cwd=workspace_path)
    except GitFailure:
        abort_rebase(workspace_path)
        raise


def diff_stat_since_base(workspace_path: Path, base_revision: str) -> str:
    """The ``--stat`` summary of the tree against the Base Revision (§16).

    Contract: ``docs/contract/mvp-runtime-contract.md`` §16 (where no
    verified snapshot exists, the Attempt continues from the branch and
    its diff against the base, P-HND-4). An unreadable range reports no
    diff rather than failing the Attempt: the diff is evidence for the
    model, never a gate.

    MVP row ids: P-HND-4.
    """
    try:
        return _run(
            ["git", "diff", "--stat", f"{base_revision}...HEAD", "--"],
            cwd=workspace_path,
        )
    except GitFailure:
        return ""


def object_exists(workspace_path: Path, revision: str) -> bool:
    """Whether ``revision`` names an object present in the workspace repository."""
    result = subprocess.run(
        ["git", "cat-file", "-e", revision],
        cwd=workspace_path,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def merge_base_of(workspace_path: Path, first: str, second: str) -> str:
    """The merge base of two revisions (the change-versus-base comparison
    point for a pull-request Attempt, §9.4). Raises :class:`GitFailure`
    where the range cannot be read."""
    return _run(["git", "merge-base", first, second], cwd=workspace_path)


def merge_tip_no_commit(
    workspace_path: Path,
    tip: str,
    *,
    author_name: str,
    author_email: str,
) -> int:
    """Merge ``tip`` into the checked-out branch without committing (§10.8).

    Uses git's default merge strategy with no rerere and no strategy
    options. Runs under the given identity (the Worker's commit identity),
    passed explicitly per command so the merge never depends on any ambient
    git configuration — ``git merge`` checks the committer identity even
    with ``--no-commit``. Returns the merge exit code: 0 where the merge
    applied cleanly, 1 where it stopped on conflicts (the merged content
    stays in the working tree either way). Any other failure raises
    :class:`GitFailure`.
    """
    result = subprocess.run(
        [
            "git",
            "-c",
            "rerere.enabled=false",
            "-c",
            f"user.name={author_name}",
            "-c",
            f"user.email={author_email}",
            "merge",
            "--no-commit",
            "--no-ff",
            tip,
        ],
        cwd=workspace_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode in (0, 1):
        return result.returncode
    detail = (result.stderr or result.stdout).strip()
    raise GitFailure(f"'git merge --no-commit --no-ff {tip}' failed: {detail}")


def unmerged_paths(workspace_path: Path) -> list[str]:
    """Repository-relative paths with unmerged index entries (§10.8)."""
    output = _run(
        ["git", "diff", "--name-only", "--diff-filter=U", "--"],
        cwd=workspace_path,
    )
    return sorted(line for line in output.splitlines() if line.strip())


def write_staged_tree(workspace_path: Path) -> str:
    """The tree object for the current index (the automatic merge result,
    §10.8). The caller stages the working tree first."""
    return _run(["git", "write-tree"], cwd=workspace_path)


def commit_tree_sha(workspace_path: Path, revision: str) -> str:
    """The tree object a revision points at (§10.4)."""
    return _run(["git", "rev-parse", f"{revision}^{{tree}}"], cwd=workspace_path)


def create_commit_with_parents(
    workspace_path: Path,
    tree: str,
    parents: Sequence[str],
    message: str,
    *,
    author_name: str,
    author_email: str,
) -> str:
    """Create a commit object for ``tree`` with exactly ``parents`` (§10.4).

    Built with ``git commit-tree`` so the parents are explicit: a
    ``MERGE_HEAD`` or any other merge state left by ``shell`` never becomes
    a parent. The author and committer are the given identity; the caller
    moves the branch ref onto the new commit.
    """
    command = ["git", "commit-tree", tree]
    for parent in parents:
        command.extend(["-p", parent])
    command.extend(["-m", message])
    env = {
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
    }
    registry = registry_from(None)
    try:
        import os

        merged = dict(os.environ)
        merged.update(env)
        result = subprocess.run(
            command,
            cwd=workspace_path,
            capture_output=True,
            text=True,
            env=merged,
            check=False,
        )
    except OSError as exc:
        redacted = registry.redact(f"{' '.join(command)!r} could not be executed: {exc}")
        raise GitFailure(redacted) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise GitFailure(registry.redact(f"{' '.join(command)!r} failed: {detail}"))
    return result.stdout.strip()


def clear_merge_state(workspace_path: Path) -> None:
    """Clear git's own merge state without touching the working tree (§10.4,
    §10.8).

    Removes ``MERGE_HEAD`` (plus ``MERGE_MSG`` and ``MERGE_MODE``) and drops
    unmerged index entries by resetting the index to ``HEAD``. The working
    tree keeps the merged content; the runtime keeps the second parent
    itself, in the Run Ledger. A ``MERGE_HEAD`` left by ``shell`` is
    therefore ignored and cleared, never a commit parent.
    """
    git_dir = _run(["git", "rev-parse", "--git-dir"], cwd=workspace_path)
    git_dir_path = (
        (workspace_path / git_dir)
        if not Path(git_dir).is_absolute()
        else Path(git_dir)
    )
    for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"):
        try:
            (git_dir_path / name).unlink(missing_ok=True)
        except OSError:
            pass
    _run(["git", "reset", "-q"], cwd=workspace_path)


def diff_names_between(
    workspace_path: Path, old: str, new: str
) -> list[str]:
    """Repository-relative paths differing between two trees (§10.4)."""
    output = _run(["git", "diff", "--name-only", old, new, "--"], cwd=workspace_path)
    return sorted(line for line in output.splitlines() if line.strip())


def read_blob_at_revision(
    workspace_path: Path, revision: str, relpath: str
) -> bytes | None:
    """The bytes of ``relpath`` as committed at ``revision`` (§10.4).

    Returns ``None`` where the path does not exist at that revision.
    """
    result = subprocess.run(
        ["git", "show", f"{revision}:{relpath}"],
        cwd=workspace_path,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    return result.stdout
