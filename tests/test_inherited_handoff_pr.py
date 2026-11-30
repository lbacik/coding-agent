"""A clean Continuation delivers verified inherited Round Handoff work as a PR.

Contract: the issue #732 Agent Brief. A clean verification-only Continuation
that claims a Round Handoff validates the inherited tree and makes no commit
must still open a pull request: the PR head is the verified remote (claimed)
ref at the validated commit and the PR diff includes the inherited
base-to-HEAD changes. Before publication the runtime verifies the claimed ref
still resolves to the validated workspace HEAD, the recorded Base Revision
is an ancestor of HEAD, the base-to-HEAD diff is nonempty, the tree is
clean, and the configured ``requires`` holds on that same tree. A moved,
missing or unverifiable ref yields ``unavailable-revision`` and no PR. An
ordinary Attempt with a clean tree at the unchanged base still returns plain
``no-changes`` (the #686 behavior).
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from support.fake_step_tracker import FakeStepTracker
from support.workflow_config import load_config

from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.effects.modules import PullRequestTarget
from coding_agent.runtime.step_operations import (
    ValidationRegistry,
    run_commit_and_push,
)
from coding_agent.runtime.step_publication import run_open_pull_request
from coding_agent.runtime.step_recovery import settle_step_effect
from coding_agent.runtime.workspace_git import AttemptWorkspaceGit, BareRepoRemote
from coding_agent.workflow.schema import result_names_for_step

ATTEMPT = "implement#732/6"
FIRST_ATTEMPT = "implement#732/4"
WORKFLOW_ID = "implement"
CONFIG_DIGEST = "cfg-digest-732"
CLAIMED_REF = "agent/implement/732/4-slug"
CONT_BRANCH = "agent/implement/732/6-slug"
ISSUE_TITLE = "Make recovery.py own its failures"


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


def _foreign_sha(repo: Path, base: str) -> str:
    tree = _git("rev-parse", f"{base}^{{tree}}", cwd=repo)
    return _git("commit-tree", tree, "-m", "foreign", cwd=repo)


def _handed_off_tree(
    repo: Path, bare: Path, *, serve: bool = True
) -> tuple[str, str]:
    """Base commit plus work commit; the bare remote serves work at the claim."""
    _init_bare(bare)
    base = _init_repo(repo)
    (repo / "work.txt").write_text("work\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "work", cwd=repo)
    work = _git("rev-parse", "HEAD", cwd=repo)
    if serve:
        _push_to_bare(repo, bare, work, CLAIMED_REF)
    return base, work


def _seed_document(
    ledger: RunLedger,
    attempt_id: str,
    text: str,
    *,
    step_id: str = "process",
    result: str = "done",
    field: str = "document",
    seq: int = 1,
) -> str:
    if not ledger.has_attempt(attempt_id):
        ledger.open_attempt(
            attempt_id, effective_configuration={"workflow": WORKFLOW_ID}
        )
    ledger.open_step_execution(attempt_id, step_id, seq)
    ledger.end_step_execution(
        attempt_id, step_id, seq, result=result, payload={field: text}
    )
    return f"{step_id}.{result}.{field}"


def _passing_registry(tree: str) -> ValidationRegistry:
    registry = ValidationRegistry()
    registry.record(tree, True)
    return registry


def _push(
    git: AttemptWorkspaceGit,
    ledger: RunLedger,
    start_commit: str,
    *,
    report_inherited_work: bool,
    claimed_work_commit: str | None = None,
    claimed_ref: str | None = None,
    claimed_base_revision: str | None = None,
) -> Any:
    return run_commit_and_push(
        git=git,
        attempt_id=ATTEMPT,
        input_type="issue",
        branch=CONT_BRANCH,
        expected_head=None,
        start_commit=start_commit,
        report_inherited_work=report_inherited_work,
        claimed_work_commit=claimed_work_commit,
        claimed_ref=claimed_ref,
        claimed_base_revision=claimed_base_revision,
        ledger=ledger,
    )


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
    from coding_agent.runtime.step_publication import (
        ClaimedRevision as _CR,
    )
    from coding_agent.runtime.step_publication import (
        PublicationContext as _PC,
    )
    from coding_agent.runtime.step_publication import (
        PullRequestBranches as _PRB,
    )

    _seed_document(ledger, ATTEMPT, "Implements the recovery change.")
    return run_open_pull_request(
        context=_PC(
            attempt_id=ATTEMPT,
            workflow_id=WORKFLOW_ID,
            input_number=732,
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


# --- commit-and-push: the inherited-work distinction ------------------------------


def test_push_flag_off_with_claim_is_plain_no_changes(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """Without the opt-in a claimed Continuation keeps today's `no-changes`."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
    git = _workspace_git(repo, bare)

    outcome = _push(
        git,
        ledger,
        work,
        report_inherited_work=False,
        claimed_work_commit=work,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision=base,
    )

    assert outcome.result == "no-changes"
    assert outcome.revision == work


def test_push_flag_on_without_claim_is_plain_no_changes(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """The opt-in without Claim-pinned coordinates changes nothing."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    _init_bare(bare)
    base = _init_repo(repo)
    git = _workspace_git(repo, bare)

    outcome = _push(git, ledger, base, report_inherited_work=True)

    assert outcome.result == "no-changes"
    assert outcome.revision == base


def test_push_flag_on_verified_yields_no_changes_with_handoff(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """Verified inherited work surfaces as `no-changes-with-handoff`."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
    git = _workspace_git(repo, bare)

    outcome = _push(
        git,
        ledger,
        work,
        report_inherited_work=True,
        claimed_work_commit=work,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision=base,
    )

    assert outcome.result == "no-changes-with-handoff"
    assert outcome.revision == work
    assert outcome.facts["claimed_ref"] == CLAIMED_REF
    assert outcome.facts["claimed_work_commit"] == work
    assert outcome.facts["base_revision"] == base
    assert outcome.facts["inherited"] is True


def test_push_moved_ref_is_unavailable_revision(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """A claimed ref serving another revision never masks as emptiness."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
    _push_to_bare(repo, bare, _foreign_sha(repo, work), CLAIMED_REF)
    git = _workspace_git(repo, bare)

    outcome = _push(
        git,
        ledger,
        work,
        report_inherited_work=True,
        claimed_work_commit=work,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision=base,
    )

    assert outcome.result == "unavailable-revision"
    assert "moved" in outcome.detail
    assert outcome.facts["claimed_ref"] == CLAIMED_REF


def test_push_missing_ref_is_unavailable_revision(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """A claimed ref serving nothing remotely is a diagnostic, not emptiness."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare, serve=False)
    git = _workspace_git(repo, bare)

    outcome = _push(
        git,
        ledger,
        work,
        report_inherited_work=True,
        claimed_work_commit=work,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision=base,
    )

    assert outcome.result == "unavailable-revision"
    assert "unavailable-revision" in outcome.detail


def test_push_non_ancestor_base_is_unavailable_revision(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """A Base Revision outside HEAD's history refuses with a diagnostic."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
    git = _workspace_git(repo, bare)
    foreign = _foreign_sha(repo, base)

    outcome = _push(
        git,
        ledger,
        work,
        report_inherited_work=True,
        claimed_work_commit=work,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision=foreign,
    )

    assert outcome.result == "unavailable-revision"
    assert "not an ancestor" in outcome.detail


def test_push_unverifiable_base_is_unavailable_revision(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """A Base Revision naming no object is unverifiable, never empty."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    _base, work = _handed_off_tree(repo, bare)
    git = _workspace_git(repo, bare)

    outcome = _push(
        git,
        ledger,
        work,
        report_inherited_work=True,
        claimed_work_commit=work,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision="0" * 40,
    )

    assert outcome.result == "unavailable-revision"
    assert "unverifiable" in outcome.detail


def test_push_revert_to_base_is_empty_diff_unavailable_revision(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """A revert restoring the base tree delivers no diff, however new the HEAD."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare, serve=False)
    _git("rm", "-q", "work.txt", cwd=repo)
    _git("commit", "-qm", "revert", cwd=repo)
    revert = _git("rev-parse", "HEAD", cwd=repo)
    assert revert != work
    _push_to_bare(repo, bare, revert, CLAIMED_REF)
    git = _workspace_git(repo, bare)

    outcome = _push(
        git,
        ledger,
        revert,
        report_inherited_work=True,
        claimed_work_commit=revert,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision=base,
    )

    assert outcome.result == "unavailable-revision"
    assert "empty" in outcome.detail
    assert outcome.facts.get("empty_diff") is True


def test_push_head_mismatch_is_unavailable_revision(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """A workspace HEAD that is not the claimed work commit cannot inherit it."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
    _git("checkout", "-q", base, cwd=repo)
    _push_to_bare(repo, bare, base, CONT_BRANCH)
    git = _workspace_git(repo, bare)

    outcome = _push(
        git,
        ledger,
        work,
        report_inherited_work=True,
        claimed_work_commit=work,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision=base,
    )

    assert outcome.result == "unavailable-revision"
    assert "not the claimed work commit" in outcome.detail


# --- open-pull-request: publishing the verified inherited head ------------------


def test_pr_inherited_opens_from_claimed_ref(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """The Continuation PR uses the verified claimed ref at the valid commit."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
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
    )

    assert outcome.result == "opened"
    assert outcome.revision == work
    assert outcome.facts["branch"] == CLAIMED_REF
    assert outcome.facts["inherited"] is True
    assert outcome.facts["claimed_ref"] == CLAIMED_REF
    assert outcome.facts["claimed_work_commit"] == work
    assert outcome.facts["base_revision"] == base
    assert git.diff_names(base, work) != []
    assert len(tracker.opened_pull_requests) == 1
    assert tracker.opened_pull_requests[0].head_branch == CLAIMED_REF


def test_pr_prefers_attempt_branch_where_it_serves_head(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """Where the Attempt branch already serves HEAD, it stays the PR head."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
    _push_to_bare(repo, bare, work, CONT_BRANCH)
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
    )

    assert outcome.result == "opened"
    assert outcome.facts["branch"] == CONT_BRANCH
    assert outcome.facts["inherited"] is True
    assert tracker.opened_pull_requests[0].head_branch == CONT_BRANCH


def test_pr_ordinary_no_claim_path_is_unchanged(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """Without Claim coordinates the PR still opens from the Attempt branch."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, _ = _handed_off_tree(repo, bare)
    git = _workspace_git(repo, bare)
    tracker = FakeStepTracker()

    outcome = _open_pr(git, tracker, ledger, base)

    assert outcome.result == "opened"
    assert outcome.facts["branch"] == CONT_BRANCH
    assert "inherited" not in outcome.facts
    assert tracker.opened_pull_requests[0].head_branch == CONT_BRANCH


def test_pr_wrong_tree_requires_is_requirement_unmet(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """Validation bound to another tree does not publish this one."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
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
        registry=_passing_registry(base),
    )

    assert outcome.result == "requirement-unmet"
    assert tracker.opened_pull_requests == []
    assert ledger.list_step_effects(ATTEMPT) == ()


def test_pr_moved_ref_is_unavailable_revision_without_intent(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """A moved claimed ref opens no PR and writes no Effect Intent."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
    _push_to_bare(repo, bare, _foreign_sha(repo, work), CLAIMED_REF)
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
    )

    assert outcome.result == "unavailable-revision"
    assert "moved" in outcome.detail
    assert tracker.opened_pull_requests == []
    assert ledger.list_step_effects(ATTEMPT) == ()


def test_pr_missing_ref_is_unavailable_revision_without_intent(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """A missing claimed ref opens no PR and writes no Effect Intent."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare, serve=False)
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
    )

    assert outcome.result == "unavailable-revision"
    assert tracker.opened_pull_requests == []
    assert ledger.list_step_effects(ATTEMPT) == ()


def test_pr_empty_diff_is_unavailable_revision(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """An empty base-to-HEAD diff has nothing to deliver and opens no PR."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, _work = _handed_off_tree(repo, bare, serve=False)
    _git("rm", "-q", "work.txt", cwd=repo)
    _git("commit", "-qm", "revert", cwd=repo)
    revert = _git("rev-parse", "HEAD", cwd=repo)
    _push_to_bare(repo, bare, revert, CLAIMED_REF)
    git = _workspace_git(repo, bare)
    tracker = FakeStepTracker()

    outcome = _open_pr(
        git,
        tracker,
        ledger,
        base,
        claimed_work_commit=revert,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision=base,
    )

    assert outcome.result == "unavailable-revision"
    assert "empty" in outcome.detail
    assert tracker.opened_pull_requests == []


def test_pr_movement_after_intent_settles_not_performed(
    tmp_path: Path, ledger: RunLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ref that moves after the intent settles `not-performed` with no PR."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
    git = _workspace_git(repo, bare)
    tracker = FakeStepTracker()
    moved = _foreign_sha(repo, work)
    calls = {"count": 0}
    real_remote_sha = git.remote_sha

    def _moving(branch: str) -> str | None:
        calls["count"] += 1
        if calls["count"] <= 2:
            return real_remote_sha(branch)
        if branch == CLAIMED_REF:
            return moved
        return real_remote_sha(branch)

    monkeypatch.setattr(git, "remote_sha", _moving)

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
    assert tracker.opened_pull_requests == []
    intents = [r for r in ledger.list_step_effects(ATTEMPT) if r.step_id == "open-pr"]
    assert len(intents) == 1
    assert intents[0].status == "not-performed"


# --- settlement: the persisted inherited pin ------------------------------------


def _record_inherited_intent(
    ledger: RunLedger,
    *,
    attempt_id: str = ATTEMPT,
    step_id: str = "open-pr",
    revision: str,
    claimed_work_commit: str,
) -> None:
    base = "b" * 40
    target = PullRequestTarget(
        head_branch=CLAIMED_REF,
        base_branch="main",
        title=ISSUE_TITLE,
        draft=False,
        revision=revision,
        claimed_ref=CLAIMED_REF,
        claimed_work_commit=claimed_work_commit,
        claimed_base_revision=base,
        inherited=True,
    )
    if not ledger.has_attempt(attempt_id):
        ledger.open_attempt(
            attempt_id, effective_configuration={"workflow": WORKFLOW_ID}
        )
    ledger.record_step_effect_intent(
        attempt_id,
        step_id,
        1,
        0,
        rendered_payload=f"open-pull-request {attempt_id}: {ISSUE_TITLE}\nbody",
        expected_target=target.to_dict(),
    )


def test_settlement_refusing_verify_is_not_performed(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """Recovery re-verification that refuses settles the intent `not-performed`."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    _, work = _handed_off_tree(repo, bare)
    _record_inherited_intent(ledger, revision=work, claimed_work_commit=work)
    tracker = FakeStepTracker()
    intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
    assert intent is not None

    settled = settle_step_effect(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        intent=intent,
        number=732,
        input_type="issue",
        verify=lambda: "unavailable-revision: the claimed ref moved",
    )

    assert settled == "not-performed"
    assert tracker.opened_pull_requests == []


def test_settlement_broken_pin_is_not_performed(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """An intent whose revision is not the claimed commit never publishes."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    _, work = _handed_off_tree(repo, bare)
    _record_inherited_intent(
        ledger, revision="0" * 40, claimed_work_commit=work
    )
    tracker = FakeStepTracker()
    intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
    assert intent is not None

    settled = settle_step_effect(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        intent=intent,
        number=732,
        input_type="issue",
    )

    assert settled == "not-performed"
    assert tracker.opened_pull_requests == []


def test_inherited_target_round_trip() -> None:
    """The persisted inherited pin round-trips; today's format is unchanged."""
    inherited = PullRequestTarget(
        head_branch=CLAIMED_REF,
        base_branch="main",
        title=ISSUE_TITLE,
        draft=False,
        revision="a" * 40,
        claimed_ref=CLAIMED_REF,
        claimed_work_commit="a" * 40,
        claimed_base_revision="b" * 40,
        inherited=True,
    )
    assert PullRequestTarget.from_dict(inherited.to_dict()) == inherited

    plain = PullRequestTarget(
        head_branch="agent/implement/7/1-x",
        base_branch="main",
        title=ISSUE_TITLE,
        draft=False,
        revision="c" * 40,
    )
    shaped = plain.to_dict()
    assert "claimed_ref" not in shaped
    assert "inherited" not in shaped
    assert PullRequestTarget.from_dict(shaped) == plain


# --- end to end: one Attempt pushes, a later Continuation delivers the PR --------


def test_end_to_end_push_then_continuation_pr(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """Attempt 1 pushes work; the verification-only Continuation PRs it."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    _init_bare(bare)
    base = _init_repo(repo)
    first_branch = "agent/implement/732/4-slug"
    git = _workspace_git(repo, bare)

    (repo / "work.txt").write_text("work\n", encoding="utf-8")
    pushed = run_commit_and_push(
        git=git,
        attempt_id=FIRST_ATTEMPT,
        input_type="issue",
        branch=first_branch,
        expected_head=None,
        start_commit=base,
        ledger=ledger,
    )
    assert pushed.result == "pushed"
    work = pushed.revision
    assert work is not None
    assert git.diff_names(base, work) == ["work.txt"]

    continued = run_commit_and_push(
        git=git,
        attempt_id=ATTEMPT,
        input_type="issue",
        branch=CONT_BRANCH,
        expected_head=None,
        start_commit=work,
        report_inherited_work=True,
        claimed_work_commit=work,
        claimed_ref=first_branch,
        claimed_base_revision=base,
        ledger=ledger,
    )
    assert continued.result == "no-changes-with-handoff"
    assert continued.revision == work

    tracker = FakeStepTracker()
    _seed_document(ledger, ATTEMPT, "Implements the recovery change.")
    from coding_agent.runtime.step_publication import (
        ClaimedRevision as _CR2,
    )
    from coding_agent.runtime.step_publication import (
        PublicationContext as _PC2,
    )
    from coding_agent.runtime.step_publication import (
        PullRequestBranches as _PRB2,
    )

    opened = run_open_pull_request(
        context=_PC2(
            attempt_id=ATTEMPT,
            workflow_id=WORKFLOW_ID,
            input_number=732,
            config_digest=CONFIG_DIGEST,
            inputs=tracker,
            code_host=tracker,
            with_body="process.done.document",
            with_requires=(("run-validation", "passed"),),
            validation_registry=_passing_registry(work),
            ledger=ledger,
            step_id="open-pr",
            seq=1,
        ),
        git=git,
        issue_title=ISSUE_TITLE,
        branches=_PRB2(
            attempt_branch=CONT_BRANCH,
            base_branch="main",
            base_revision=base,
        ),
        claimed=_CR2(
            claimed_work_commit=work,
            claimed_ref=first_branch,
            claimed_base_revision=base,
        ),
    )
    assert opened.result == "opened"
    assert opened.revision == work
    assert opened.facts["branch"] == first_branch
    assert opened.facts["inherited"] is True
    assert tracker.opened_pull_requests[0].head_branch == first_branch
    assert git.diff_names(base, opened.revision or "") == ["work.txt"]


# --- static: conditional result sets and route coverage ---------------------------


def test_result_names_for_step_conditional() -> None:
    """The inherited pair is conditional on the opt-in; the PR result is new."""
    assert result_names_for_step(
        None, None, "commit-and-push", (), "issue"
    ) == ["pushed", "no-changes", "error", "limit-exceeded"]
    assert result_names_for_step(
        None, None, "commit-and-push", (), "issue", True
    ) == [
        "pushed",
        "no-changes",
        "no-changes-with-handoff",
        "unavailable-revision",
        "error",
        "limit-exceeded",
    ]
    assert "unavailable-revision" in result_names_for_step(
        None, None, "open-pull-request", (), "issue"
    )


def _config_text(
    *, push_with: str, push_routes: str, open_pr_routes: str
) -> str:
    return (
        "version: 4\n"
        "target:\n"
        "  kind: github\n"
        "  repository: OWNER/REPO\n"
        "  base-branch: main\n"
        "  token-env: GITHUB_TOKEN\n"
        "models:\n"
        "  sonnet:\n"
        "    provider: anthropic\n"
        "    model: claude-sonnet-5\n"
        "    endpoint: messages\n"
        "    effort: medium\n"
        "    api-key-env: ANTHROPIC_API_KEY\n"
        "    prices-usd-per-mtok: {input: 2.00, output: 10.00,"
        " cache-read: 0.20, cache-write: 2.50}\n"
        "    context-window-tokens: 1000000\n"
        "    context-threshold-tokens: 80000\n"
        "    output-cap-tokens: 32000\n"
        "workflows:\n"
        "  implement:\n"
        "    model: sonnet\n"
        "    input: {type: issue, label: agent:implement}\n"
        "    limits: {cost-usd: 6, effective-tokens: 1500000,"
        " tool-calls: 300, wall-clock-minutes: 30}\n"
        "    start: process\n"
        "    defaults:\n"
        "      max-executions: 1\n"
        "      routes: {error: hard-handoff, limit-exceeded: hard-handoff}\n"
        "    steps:\n"
        "      process:\n"
        "        agent:\n"
        "          tools: [workspace-read]\n"
        "          results:\n"
        "            done: {summary: document}\n"
        "            blocked: {reason: document}\n"
        "        routes: {done: push, blocked: {end: blocked}}\n"
        f"      push:\n"
        f"        operation: commit-and-push\n"
        f"{push_with}"
        f"        routes: {{{push_routes}}}\n"
        "      open-pr:\n"
        "        operation: open-pull-request\n"
        "        with: {body: process.done.summary}\n"
        f"        routes: {{{open_pr_routes}}}\n"
        "      hard-handoff:\n"
        "        operation: commit-and-push\n"
        "        routes: {pushed: {end: unfinished},"
        " no-changes: {end: unfinished}, error: {end: failed},"
        " limit-exceeded: {end: failed}}\n"
    )


def _write_config(tmp_path: Path, text: str) -> Path:
    config = tmp_path / "workflows.yaml"
    config.write_text(text, encoding="utf-8")
    return config


def test_opted_in_routes_are_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documented handoff pattern validates: opt-in plus full routing."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    config = _write_config(
        tmp_path,
        _config_text(
            push_with="        with: {report-inherited-work: true}\n",
            push_routes=(
                "pushed: open-pr, no-changes-with-handoff: open-pr,"
                " no-changes: {end: blocked},"
                " unavailable-revision: {end: blocked}"
            ),
            open_pr_routes=(
                "opened: {end: completed}, already-open: {end: completed},"
                " unavailable-revision: {end: blocked}"
            ),
        ),
    )

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None
    push = cfg.workflows["implement"].steps["push"]
    assert push.with_report_inherited_work is True


def test_inherited_route_without_flag_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Routing the inherited result without opting in names the result."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    config = _write_config(
        tmp_path,
        _config_text(
            push_with="",
            push_routes=(
                "pushed: open-pr, no-changes-with-handoff: open-pr,"
                " no-changes: {end: blocked}"
            ),
            open_pr_routes=(
                "opened: {end: completed}, already-open: {end: completed},"
                " unavailable-revision: {end: blocked}"
            ),
        ),
    )

    _, faults = load_config(config)

    assert faults
    assert any("no-changes-with-handoff" in str(fault) for fault in faults)


def test_opted_in_unrouted_inherited_result_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opting in without routing the new results fails route coverage."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    config = _write_config(
        tmp_path,
        _config_text(
            push_with="        with: {report-inherited-work: true}\n",
            push_routes="pushed: open-pr, no-changes: {end: blocked}",
            open_pr_routes=(
                "opened: {end: completed}, already-open: {end: completed},"
                " unavailable-revision: {end: blocked}"
            ),
        ),
    )

    _, faults = load_config(config)

    assert faults
    assert any("no-changes-with-handoff" in str(fault) for fault in faults)


def test_open_pr_unrouted_unavailable_revision_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An `open-pull-request` table must route the new business result."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    config = _write_config(
        tmp_path,
        _config_text(
            push_with="        with: {report-inherited-work: true}\n",
            push_routes=(
                "pushed: open-pr, no-changes-with-handoff: open-pr,"
                " no-changes: {end: blocked},"
                " unavailable-revision: {end: blocked}"
            ),
            open_pr_routes=(
                "opened: {end: completed}, already-open: {end: completed}"
            ),
        ),
    )

    _, faults = load_config(config)

    assert faults
    assert any("unavailable-revision" in str(fault) for fault in faults)


def test_plain_push_without_flag_is_still_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ordinary #686 empty-work route validates unchanged without the flag."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    config = _write_config(
        tmp_path,
        _config_text(
            push_with="",
            push_routes="pushed: open-pr, no-changes: {end: blocked}",
            open_pr_routes=(
                "opened: {end: completed}, already-open: {end: completed},"
                " unavailable-revision: {end: blocked}"
            ),
        ),
    )

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None
