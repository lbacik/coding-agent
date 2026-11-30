"""A Pickup Continuation that pushes new work opens an ordinary pull request.

Contract: issue #777. A Continuation whose HEAD is the claimed work commit
keeps the inherited path; a Continuation whose HEAD is a new commit on top
of the claimed work commit opens an ordinary pull request from its attempt
branch, provided the claimed commit is an ancestor of HEAD. A HEAD that does
not descend from the claimed commit is refused with ``unavailable-revision``.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from support.fake_step_tracker import FakeStepTracker

from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.effects.modules import PullRequestEffect, PullRequestTarget
from coding_agent.runtime.step_operations import ValidationRegistry
from coding_agent.runtime.step_publication import run_open_pull_request
from coding_agent.runtime.step_recovery import settle_step_effect
from coding_agent.runtime.workspace_git import AttemptWorkspaceGit, BareRepoRemote

ATTEMPT = "implement#777/3"
WORKFLOW_ID = "implement"
CONFIG_DIGEST = "cfg-digest-777"
CLAIMED_REF = "agent/implement/777/2-slug"
CONT_BRANCH = "agent/implement/777/3-slug"
ISSUE_TITLE = "Continuation new work PR"


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[RunLedger]:
    handle = RunLedger(tmp_path / "state" / "run-ledger.sqlite3")
    yield handle
    handle.close()


def _git(*args: str, cwd: Path) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def _init_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", cwd=path)
    _git("config", "user.email", "agent@example.com", cwd=path)
    _git("config", "user.name", "agent", cwd=path)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git("add", "-A", cwd=path)
    _git("commit", "-qm", "initial", cwd=path)
    return _git("rev-parse", "HEAD", cwd=path)


def _init_bare(bare: Path) -> Path:
    completed = subprocess.run(
        ["git", "init", "-q", "--bare", str(bare)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return bare


def _workspace_git(repo: Path, bare: Path) -> AttemptWorkspaceGit:
    return AttemptWorkspaceGit(
        repo,
        "agent",
        "1+agent@users.noreply.github.com",
        BareRepoRemote(repo, bare),
    )


def _push_to_bare(repo: Path, bare: Path, sha: str, branch: str) -> None:
    completed = subprocess.run(
        ["git", "push", "-q", str(bare), f"+{sha}:refs/heads/{branch}"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def _handed_off_tree(repo: Path, bare: Path) -> tuple[str, str]:
    _init_bare(bare)
    base = _init_repo(repo)
    (repo / "work.txt").write_text("work\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "work", cwd=repo)
    work = _git("rev-parse", "HEAD", cwd=repo)
    _push_to_bare(repo, bare, work, CLAIMED_REF)
    return base, work


def _seed_document(ledger: RunLedger, attempt_id: str, text: str) -> str:
    if not ledger.has_attempt(attempt_id):
        ledger.open_attempt(attempt_id, effective_configuration={"workflow": WORKFLOW_ID})
    ledger.open_step_execution(attempt_id, "process", 1)
    ledger.end_step_execution(attempt_id, "process", 1, result="done", payload={"document": text})
    return "process.done.document"


def _passing_registry(tree: str) -> ValidationRegistry:
    registry = ValidationRegistry()
    registry.record(tree, True)
    return registry


def _open_pr(
    git: AttemptWorkspaceGit,
    tracker: FakeStepTracker,
    ledger: RunLedger,
    base: str,
    *,
    claimed_work_commit: str | None = None,
    claimed_ref: str | None = None,
    claimed_base_revision: str | None = None,
    with_requires: tuple[tuple[str, str], ...] = (),
    registry: ValidationRegistry | None = None,
) -> Any:
    from coding_agent.runtime.step_publication import ClaimedRevision as _CR
    from coding_agent.runtime.step_publication import PublicationContext as _PC
    from coding_agent.runtime.step_publication import PullRequestBranches as _PRB

    _seed_document(ledger, ATTEMPT, "Implements the new work.")
    return run_open_pull_request(
        context=_PC(
            attempt_id=ATTEMPT,
            workflow_id=WORKFLOW_ID,
            input_number=777,
            config_digest=CONFIG_DIGEST,
            inputs=tracker,
            code_host=tracker,
            with_body="process.done.document",
            with_requires=with_requires,
            validation_registry=registry,
            ledger=ledger,
            step_id="open-pr",
            seq=1,
        ),
        git=git,
        issue_title=ISSUE_TITLE,
        branches=_PRB(
            attempt_branch=CONT_BRANCH,
            base_branch="main",
            base_revision=base,
        ),
        claimed=_CR(
            claimed_work_commit=claimed_work_commit,
            claimed_ref=claimed_ref,
            claimed_base_revision=claimed_base_revision,
        ),
    )


def _commit_extra(repo: Path) -> str:
    (repo / "extra.txt").write_text("extra\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "extra", cwd=repo)
    return _git("rev-parse", "HEAD", cwd=repo)


def test_new_commit_on_claimed_opens_ordinary_pr(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """HEAD one ahead of the claim opens an ordinary PR from the attempt branch."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
    new_head = _commit_extra(repo)
    assert new_head != work
    _push_to_bare(repo, bare, new_head, CONT_BRANCH)
    git = _workspace_git(repo, bare)
    assert git.is_ancestor(work, new_head)
    tracker = FakeStepTracker()

    outcome = _open_pr(
        git,
        tracker,
        ledger,
        base,
        claimed_work_commit=work,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision=base,
        with_requires=(("run-validation", "passed"),),
        registry=_passing_registry(new_head),
    )

    assert outcome.result == "opened"
    assert outcome.revision == new_head
    assert outcome.facts["branch"] == CONT_BRANCH
    assert outcome.facts["revision"] == new_head
    assert "inherited" not in outcome.facts
    assert tracker.opened_pull_requests[0].head_branch == CONT_BRANCH
    intents = [r for r in ledger.list_step_effects(ATTEMPT) if r.step_id == "open-pr"]
    assert len(intents) == 1
    assert intents[0].status == "receipt"
    assert intents[0].expected_target.get("inherited") is not True
    assert intents[0].expected_target.get("head_branch") == CONT_BRANCH


def test_new_commit_ordinary_target_check_is_none() -> None:
    """Recovery replay of an ordinary continuation PR has no precondition."""
    target = PullRequestTarget(
        head_branch=CONT_BRANCH,
        base_branch="main",
        title=ISSUE_TITLE,
        draft=False,
        revision="a" * 40,
    )
    effect = PullRequestEffect()
    assert effect.check(None, None, None, target) is None  # type: ignore[arg-type]


def test_head_not_descending_from_claim_is_unavailable(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """HEAD outside the claimed history cannot open a PR."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
    _git("checkout", "-q", base, cwd=repo)
    git = _workspace_git(repo, bare)
    assert git.head_sha() == base
    assert not git.is_ancestor(work, base)
    tracker = FakeStepTracker()

    outcome = _open_pr(
        git,
        tracker,
        ledger,
        base,
        claimed_work_commit=work,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision=base,
    )

    assert outcome.result == "unavailable-revision"
    assert "does not descend" in outcome.detail
    assert tracker.opened_pull_requests == []
    assert ledger.list_step_effects(ATTEMPT) == ()


def test_foreign_head_not_descending_from_claim_is_unavailable(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """A foreign HEAD is refused even though it differs from the claim."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
    tree = _git("rev-parse", f"{base}^{{tree}}", cwd=repo)
    foreign = _git("commit-tree", tree, "-m", "foreign", cwd=repo)
    _git("checkout", "-q", foreign, cwd=repo)
    git = _workspace_git(repo, bare)
    assert git.head_sha() == foreign
    tracker = FakeStepTracker()

    outcome = _open_pr(
        git,
        tracker,
        ledger,
        base,
        claimed_work_commit=work,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision=base,
    )

    assert outcome.result == "unavailable-revision"
    assert "does not descend" in outcome.detail
    assert tracker.opened_pull_requests == []
    assert ledger.list_step_effects(ATTEMPT) == ()


def test_recovery_replays_ordinary_continuation_pr(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """Settlement of the ordinary continuation intent performs the write once."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
    new_head = _commit_extra(repo)
    _push_to_bare(repo, bare, new_head, CONT_BRANCH)
    git = _workspace_git(repo, bare)
    tracker = FakeStepTracker()

    outcome = _open_pr(
        git,
        tracker,
        ledger,
        base,
        claimed_work_commit=work,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision=base,
        with_requires=(("run-validation", "passed"),),
        registry=_passing_registry(new_head),
    )
    assert outcome.result == "opened"

    # A fresh tracker replays the persisted ordinary intent: the PR is found
    # by marker lookup and settles as a receipt without a second write.
    fresh = FakeStepTracker()
    fresh.opened_pull_requests.extend(tracker.opened_pull_requests)
    # Mirror the stored marker lookup by reusing the same marker payload:
    # the second open finds the existing PR via the effect driver.
    intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
    assert intent is not None
    persisted = PullRequestTarget.from_dict(intent.expected_target)
    assert persisted.inherited is False
    assert PullRequestEffect().check(fresh, fresh, None, persisted) is None  # type: ignore[arg-type]
    settled = settle_step_effect(
        inputs=fresh,
        code_host=fresh,
        ledger=ledger,
        intent=intent,
        number=777,
        input_type="issue",
    )
    assert settled == "receipt"
