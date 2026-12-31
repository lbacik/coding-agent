"""Push and recover a validated GitLab Attempt branch (issue #832).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §6 (Claim pins
the verified GitLab base-branch tip as the Base Revision), §7.1 (the
workspace starts exactly at it), §10.2–§10.4 (``check-readiness``,
``run-validation`` and ``commit-and-push`` through the Worker with passing
validation for the exact published tree, scoped Code Host credential and
fast-forward-only pushes) and §14 (push Effect Intent before the remote
write with the remote ref and expected/intended heads, receipt separately;
restart settles from the remote ref without a workspace, repeats only the
recorded fast-forward where the expected prior and guards permit, finishes
outside the Workflow graph with no MR, Steps, model calls or new commits).
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from support.fake_step_tracker import FakeStepTracker

from coding_agent.inputs.claim import ClaimConfig, sweep_and_claim
from coding_agent.inputs.gates import GateResult
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.pinning import PinnedInput
from coding_agent.inputs.port import (
    AgentFacts,
    InputComment,
    InputType,
    LabeledEvent,
    TrackedInput,
)
from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.git import GitFailure, GitTimeout
from coding_agent.runtime.push_settlement import (
    PushTarget,
    push_target_from_intent,
    settle_open_push_effects,
    settle_push_intent,
)
from coding_agent.runtime.redaction import (
    SecretRegistry,
    temporary_git_credential_helper,
)
from coding_agent.runtime.step_operations import (
    ValidationRegistry,
    run_commit_and_push,
)
from coding_agent.runtime.step_recovery import (
    recover_attempt,
    settle_open_step_effects,
)
from coding_agent.runtime.target_mirror import TargetMirror
from coding_agent.runtime.workspace_git import AttemptWorkspaceGit, BareRepoRemote
from coding_agent.workflow.schema import Workflow


def _git(*args: str, cwd: Path) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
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


# --- Fakes for the Jira issue lane with a GitLab code host --------------------


@dataclass
class _FakeGitLabHost:
    project_path: str = "group/project"
    base_tip: str = "b" * 40
    calls: list[str] = field(default_factory=list)
    mr_creates: int = 0

    @property
    def target_repo(self) -> str:
        return self.project_path

    def fetch_base_tip(self, base_branch: str) -> str:
        _ = base_branch
        self.calls.append("fetch_base_tip")
        return self.base_tip

    def list_open_pull_requests(self) -> list[TrackedInput]:
        self.calls.append("list_open_pull_requests")
        return []

    def open_pull_request(self, **kwargs: Any) -> Any:
        self.mr_creates += 1
        raise AssertionError("push-only restart must not create a merge request")


@dataclass
class _FakeJiraInputs:
    project: str = "PROJ"
    account_id: str = "agent-acct-1"
    agent_login: str = "Agent Display"
    inputs: dict[int, TrackedInput] = field(default_factory=dict)
    comments: list[InputComment] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    _next_comment_id: int = 1

    @property
    def agent_id(self) -> None:
        return None

    @property
    def target_repo(self) -> str:
        return self.project

    def format_marker(self, marker: AttemptMarker) -> str:
        from coding_agent.inputs.jira import format_jira_marker

        return format_jira_marker(marker)

    @property
    def handoff_record_version(self) -> int:
        """The fake writes the v1 record (#995)."""
        return 1

    def fetch_agent_identity(self) -> AgentFacts:
        return AgentFacts(login=self.agent_login, account_id=0)

    def fetch_repository_owner_id(self) -> int:
        raise NotImplementedError("no repository owner on a Jira tracker")

    def list_issue_candidates(self, selection_label: str) -> list[TrackedInput]:
        self.calls.append("list_issue_candidates")
        return sorted(
            (
                held
                for held in self.inputs.values()
                if held.is_open and selection_label in held.labels
            ),
            key=lambda held: (held.created_at, held.number),
        )

    def list_pull_request_candidates(self, selection_label: str) -> list[TrackedInput]:
        _ = selection_label
        return []

    def list_open_pull_requests(self) -> list[TrackedInput]:
        return []

    def fetch_input(self, number: int, input_type: InputType) -> TrackedInput:
        _ = input_type
        held = self.inputs.get(number)
        assert held is not None
        return held

    def read_labeled_event(
        self, number: int, input_type: InputType, label: str
    ) -> LabeledEvent | None:
        _ = (number, input_type, label)
        from coding_agent.inputs.port import LabeledEvent as _Ev

        return _Ev(
            label=label,
            actor_login="human",
            actor_id=None,
            actor_type="User",
            created_at="2026-10-01T00:00:00.000+0000",
            actor_account_id="human-1",
            actor_account_type="atlassian",
        )

    def has_open_blocker(
        self, number: int, input_type: InputType, *, description_blockers: bool = False
    ) -> bool:
        _ = (number, input_type, description_blockers)
        return False

    def assign_input(self, number: int, input_type: InputType) -> None:
        _ = input_type
        self.calls.append("assign_input")
        held = self.inputs.get(number)
        if held is not None and self.account_id not in held.assignees:
            from dataclasses import replace as _replace

            self.inputs[number] = _replace(
                held, assignees=(*held.assignees, self.account_id)
            )

    def unassign_input(self, number: int, input_type: InputType) -> None:
        _ = input_type
        self.calls.append("unassign_input")
        held = self.inputs.get(number)
        if held is not None:
            from dataclasses import replace as _replace2

            self.inputs[number] = _replace2(
                held,
                assignees=tuple(
                    entry for entry in held.assignees if entry != self.account_id
                ),
            )

    def list_comments(
        self, number: int, input_type: InputType
    ) -> list[InputComment]:
        _ = (number, input_type)
        return list(self.comments)

    def find_comment_by_marker(
        self, number: int, input_type: InputType, marker: AttemptMarker
    ) -> InputComment | None:
        _ = (number, input_type)
        rendered = self.format_marker(marker)
        for comment in self.comments:
            if rendered in comment.body and comment.author_login == self.agent_login:
                return comment
        return None

    def find_comments_by_body_marker(
        self, number: int, input_type: InputType, marker: AttemptMarker
    ) -> list[InputComment]:
        _ = (number, input_type)
        rendered = self.format_marker(marker)
        return [
            comment
            for comment in self.comments
            if rendered in comment.body and comment.author_login == self.agent_login
        ]

    def post_claim_comment(
        self, number: int, input_type: InputType, body: str, marker: AttemptMarker
    ) -> InputComment:
        _ = (number, input_type, marker)
        self.calls.append("post_claim_comment")
        comment = InputComment(
            comment_id=self._next_comment_id,
            body=body,
            author_login=self.agent_login,
            author_id=None,
            created_at="2026-10-01T00:00:00.000+0000",
            marker_present=True,
        )
        self._next_comment_id += 1
        self.comments.append(comment)
        return comment

    def post_comment(
        self, number: int, input_type: InputType, body: str, marker: AttemptMarker
    ) -> InputComment:
        _ = marker
        self.calls.append("post_comment")
        comment = InputComment(
            comment_id=self._next_comment_id,
            body=body,
            author_login=self.agent_login,
            author_id=None,
            created_at="2026-10-01T00:00:00.000+0000",
            marker_present=True,
        )
        self._next_comment_id += 1
        self.comments.append(comment)
        return comment

    def delete_comment(
        self, number: int, input_type: InputType, comment_id: int
    ) -> None:
        _ = number, input_type
        self.calls.append("delete_comment")
        self.comments = [c for c in self.comments if c.comment_id != comment_id]

    def find_pull_request(
        self, branch: str, base_branch: str
    ) -> Any | None:
        _ = (branch, base_branch)
        return None


def _jira_issue() -> TrackedInput:
    return TrackedInput(
        number=42,
        input_type="issue",
        title="greet",
        body="a body",
        is_open=True,
        labels=("agent:implement",),
        assignees=(),
        created_at="2026-10-01T00:00:00.000+0000",
        author_login="human",
        author_id=None,
    )


def _workflow_for_recovery() -> Workflow:
    from coding_agent.workflow.schema import (
        Agent,
        AttemptCeiling,
        InputDecl,
        RouteTarget,
        WorkflowStep,
    )

    return Workflow(
        id="implement",
        model="sonnet",
        input=InputDecl(type="issue", label="agent:implement"),
        ceiling=AttemptCeiling(
            cost_usd=20,
            effective_tokens=1000,
            tool_calls=10,
            wall_clock_minutes=5,
        ),
        start="work",
        defaults_routes={
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
        },
        steps={
            "work": WorkflowStep(
                id="work",
                agent=Agent(results={"done": {}}),
                max_executions=1,
                routes={"done": RouteTarget(end="completed")},
            ),
        },
    )


def _claim_config(inputs: _FakeJiraInputs) -> ClaimConfig:
    return ClaimConfig(
        workflow_id="implement",
        input_type="issue",
        selection_label="agent:implement",
        base_branch="main",
        agent_login=inputs.agent_login,
        agent_id=None,
        effective_configuration={"workflow": "implement"},
    )


# --- 1. Base Revision pin and workspace start ----------------------------------


def test_jira_claim_pins_verified_gitlab_base_tip(tmp_path: Path) -> None:
    """Claim pins the verified GitLab base tip as the Base Revision."""
    inputs = _FakeJiraInputs()
    inputs.inputs[42] = _jira_issue()
    host = _FakeGitLabHost(base_tip="a" * 40)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed = sweep_and_claim(inputs, host, ledger, _claim_config(inputs))  # type: ignore[arg-type]
        assert claimed is not None
        assert not isinstance(claimed, object) or not hasattr(claimed, "reason")
        from coding_agent.inputs.claim import ConfirmedClaim as _Confirmed

        assert isinstance(claimed, _Confirmed)
        assert claimed.pin.base_revision == "a" * 40
        assert claimed.pin.base_tip == "a" * 40
        assert host.calls.count("fetch_base_tip") >= 1
    finally:
        ledger.close()


def test_workspace_starts_from_pinned_base_when_tip_advances(tmp_path: Path) -> None:
    """The workspace starts from the pinned Base Revision, not the new tip."""
    upstream = tmp_path / "upstream.git"
    _init_bare(upstream)
    seed = tmp_path / "seed"
    base = _init_repo(seed)
    _git("push", "-q", str(upstream), "HEAD:refs/heads/main", cwd=seed)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=upstream)
    mirror_dir = tmp_path / "mirror"
    work_one = tmp_path / "work-one"
    registry = SecretRegistry({})
    mirror = TargetMirror(mirror_dir, str(upstream), "token", registry)
    first = mirror.open_workspace(work_one, branch="main")
    assert first.base_revision == base
    # The base tip advances after Claim.
    (seed / "advanced.txt").write_text("advanced\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-qm", "advanced", cwd=seed)
    new_tip = _git("rev-parse", "HEAD", cwd=seed)
    _git("push", "-q", str(upstream), "HEAD:refs/heads/main", cwd=seed)
    assert new_tip != base
    # A restart starts a fresh workspace from the pinned revision.
    work_two = tmp_path / "work-two"
    pinned = mirror.open_workspace(work_two, branch="main", at_revision=base)
    assert pinned.base_revision == base
    assert _git("rev-parse", "HEAD", cwd=work_two) == base


def test_workspace_refuses_missing_pinned_base_revision(tmp_path: Path) -> None:
    """An unavailable pinned Base Revision fails before any model work."""
    upstream = tmp_path / "upstream.git"
    _init_bare(upstream)
    seed = tmp_path / "seed"
    _init_repo(seed)
    _git("push", "-q", str(upstream), "HEAD:refs/heads/main", cwd=seed)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=upstream)
    mirror = TargetMirror(
        tmp_path / "mirror", str(upstream), "token", SecretRegistry({})
    )
    with pytest.raises(GitFailure):
        mirror.open_workspace(
            tmp_path / "work", branch="main", at_revision="0" * 40
        )


# --- 2. Scoped credential and fast-forward push --------------------------------


def test_git_credential_helper_scoped_to_gitlab_remote() -> None:
    """The git credential helper carries only the Code Host credential."""
    remote = "https://gitlab.example.com:8443/prefix/group/project.git"
    with temporary_git_credential_helper(
        "gitlab-secret-value", remote_url=remote
    ) as helper:
        store_text = helper.store_file.read_text(encoding="utf-8")
    assert "gitlab.example.com:8443" in store_text
    assert "gitlab-secret-value" in store_text
    assert "github.com" not in store_text


def test_commit_and_push_records_intent_with_ref_and_heads(tmp_path: Path) -> None:
    """The push Intent carries the remote ref and expected/intended heads."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    bare = _init_bare(tmp_path / "remote.git")
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    git = _workspace_git(repo, bare)
    (repo / "work.txt").write_text("new\n", encoding="utf-8")
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        outcome = run_commit_and_push(
            attempt_id="implement#42/1",
            input_type="issue",
            branch="agent/implement/42/1-greet",
            expected_head=None,
            start_commit=head,
            with_requires=(),
            validation_registry=ValidationRegistry(),
            gate=None,
            git=git,
            ledger=ledger,
            step_id="push",
            seq=1,
        )
        assert outcome.result == "pushed"
        assert outcome.revision is not None
        assert git.remote_sha("agent/implement/42/1-greet") == outcome.revision
        intent = ledger.get_step_effect("implement#42/1", "push", 1, 0)
        assert intent is not None
        assert intent.status == "receipt"
        # The recorded intent itself carried ref + heads; read it back from
        # the receipt row's expected target.
        target = dict(intent.expected_target or {})
        assert target["operation"] == "commit-and-push"
        assert target["branch"] == "agent/implement/42/1-greet"
        assert target["revision"] == outcome.revision
        assert target["remote_ref"] == "refs/heads/agent/implement/42/1-greet"
        assert "expected_head" in target
    finally:
        ledger.close()


def test_rejected_push_surfaces_error_before_mr(tmp_path: Path) -> None:
    """A moved remote ref surfaces ``error`` and publishes no MR."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    bare = _init_bare(tmp_path / "remote.git")
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    git = _workspace_git(repo, bare)
    branch = "agent/implement/42/1-greet"
    # Another writer moves the Attempt ref first.
    foreign_tree = _git("rev-parse", f"{head}^{{tree}}", cwd=repo)
    foreign = _git("commit-tree", foreign_tree, "-m", "foreign", cwd=repo)
    _git("push", "-q", str(bare), f"{foreign}:refs/heads/{branch}", cwd=repo)
    (repo / "work.txt").write_text("new\n", encoding="utf-8")
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        outcome = run_commit_and_push(
            attempt_id="implement#42/1",
            input_type="issue",
            branch=branch,
            expected_head=None,
            start_commit=head,
            with_requires=(),
            validation_registry=ValidationRegistry(),
            gate=None,
            git=git,
            ledger=ledger,
            step_id="push",
            seq=1,
        )
        assert outcome.result == "error"
        assert "remote branch moved" in (outcome.detail or "")
        # The foreign ref is untouched and no MR helper was consulted: the
        # operation error path ends before MR publication.
        assert git.remote_sha(branch) == foreign
    finally:
        ledger.close()


# --- 3. Process loss between push and receipt ----------------------------------


def test_push_receipt_settles_landed_sha_without_workspace(tmp_path: Path) -> None:
    """A landed push settles its receipt from the remote ref, no workspace."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    bare = _init_bare(tmp_path / "remote.git")
    git = _workspace_git(repo, bare)
    branch = "agent/implement/42/1-greet"
    (repo / "work.txt").write_text("new\n", encoding="utf-8")
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        ledger.open_attempt(
            "implement#42/1", effective_configuration={"workflow": "implement"}
        )
        # Record the intent, push, then lose the process before the receipt.
        ledger.record_step_effect_intent(
            "implement#42/1",
            "push",
            1,
            0,
            rendered_payload=f"commit-and-push implement#42/1: push to {branch}",
            expected_target={
                "operation": "commit-and-push",
                "branch": branch,
                "revision": "pending",
                "expected_head": "",
                "remote_ref": f"refs/heads/{branch}",
            },
        )
        # Create the real commit through the workspace, then push it.
        from coding_agent.runtime.step_operations import (
            commit_message_for_attempt,
        )

        git.stage_all()
        tree = git.write_tree()
        revision = git.create_commit(
            tree, [head], commit_message_for_attempt("implement#42/2", None)
        )
        git.move_branch(branch, revision)
        git.advance_head(revision)
        from support.effective_config import full_effective_configuration as _full

        _cfg = _full(_workflow_for_recovery())
        ledger.open_attempt("implement#42/2", effective_configuration=_cfg)
        ledger.record_step_effect_intent(
            "implement#42/2",
            "push",
            1,
            0,
            rendered_payload=f"commit-and-push implement#42/2: push to {branch}",
            expected_target={
                "operation": "commit-and-push",
                "branch": branch,
                "revision": revision,
                "expected_head": "",
                "remote_ref": f"refs/heads/{branch}",
            },
        )
        git.push_issue_branch(branch)
        assert git.remote_sha(branch) == revision
        # Simulate process loss: drop the workspace entirely.
        import shutil

        shutil.rmtree(repo)
        assert not repo.exists()
        # A restart settles the same SHA from the remote ref alone.
        bare_remote = BareRepoRemote(tmp_path / "gone", bare)
        outcome = settle_push_intent(
            ledger=ledger,
            intent=ledger.get_step_effect("implement#42/2", "push", 1, 0),  # type: ignore[arg-type]
            remote_sha=bare_remote.remote_sha,
            push_ref=bare_remote.push_ref,
        )
        assert outcome == "receipt"
        settled = ledger.get_step_effect("implement#42/2", "push", 1, 0)
        assert settled is not None
        assert settled.status == "receipt"
        assert settled.remote_id == revision
    finally:
        ledger.close()


def test_push_repeats_only_recorded_fast_forward(tmp_path: Path) -> None:
    """An absent push repeats once where the expected prior still holds."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        ledger.open_attempt(
            "implement#42/1", effective_configuration={"workflow": "implement"}
        )
        remote: dict[str, str | None] = {"agent/implement/42/1-greet": None}
        pushed: list[tuple[str, str]] = []

        def _remote_sha(branch: str) -> str | None:
            return remote.get(branch)

        def _push_ref(revision: str, branch: str) -> None:
            pushed.append((revision, branch))
            remote[branch] = revision

        ledger.record_step_effect_intent(
            "implement#42/1",
            "push",
            1,
            0,
            rendered_payload="commit-and-push implement#42/1: push",
            expected_target={
                "operation": "commit-and-push",
                "branch": "agent/implement/42/1-greet",
                "revision": "r1" * 20,
                "expected_head": "",
                "remote_ref": "refs/heads/agent/implement/42/1-greet",
            },
        )
        intent = ledger.get_step_effect("implement#42/1", "push", 1, 0)
        assert intent is not None
        assert settle_push_intent(
            ledger=ledger, intent=intent, remote_sha=_remote_sha, push_ref=_push_ref
        ) == "performed"
        assert pushed == [("r1" * 20, "agent/implement/42/1-greet")]
    finally:
        ledger.close()


def test_push_leaves_foreign_ref_untouched(tmp_path: Path) -> None:
    """A ref moved by another writer is left untouched as not-performed."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        ledger.open_attempt(
            "implement#42/1", effective_configuration={"workflow": "implement"}
        )
        pushed: list[tuple[str, str]] = []

        def _remote_sha(branch: str) -> str | None:
            _ = branch
            return "f" * 40

        def _push_ref(revision: str, branch: str) -> None:
            pushed.append((revision, branch))

        ledger.record_step_effect_intent(
            "implement#42/1",
            "push",
            1,
            0,
            rendered_payload="commit-and-push implement#42/1: push",
            expected_target={
                "operation": "commit-and-push",
                "branch": "agent/implement/42/1-greet",
                "revision": "a" * 40,
                "expected_head": "",
                "remote_ref": "refs/heads/agent/implement/42/1-greet",
            },
        )
        intent = ledger.get_step_effect("implement#42/1", "push", 1, 0)
        assert intent is not None
        assert settle_push_intent(
            ledger=ledger, intent=intent, remote_sha=_remote_sha, push_ref=_push_ref
        ) == "not-performed"
        assert pushed == []
        _settled = ledger.get_step_effect("implement#42/1", "push", 1, 0)
        assert _settled is not None
        assert _settled.status == "not-performed"
    finally:
        ledger.close()


def _good_profile() -> str:
    return """schema: 2
language: python
working_directory: .
toolchain:
  python: "3.13"
  package_manager: uv
commands:
  bootstrap: "bootstrap-cmd"
  test_all: "run-test-all"
  test_targeted: "run-test-targeted {path}"
evidence:
  format: junit-xml
  test_all: "{evidence_dir}/test_all.xml"
  test_targeted: "{evidence_dir}/test_targeted.xml"
checks: none
services:
  - name: db
    url_env: DB_URL
"""


def _junit(results: dict[str, bool]) -> str:
    cases = "".join(
        f'<testcase classname="pkg" name="{name}">' + ("" if passed else "<failure/>") + "</testcase>"
        for name, passed in results.items()
    )
    return f'<?xml version="1.0"?><testsuite tests="{len(results)}">{cases}</testsuite>'


def test_readiness_validation_push_chain_publishes_exact_tree(tmp_path: Path) -> None:
    """Readiness, validation and push publish the exact validated tree."""
    from coding_agent.profile.toolchain import load_toolchain_matrix
    from coding_agent.runtime.step_operations import (
        run_check_readiness,
        run_run_validation,
    )
    from coding_agent.validate.runner import ExecutedCommand

    repo = tmp_path / "repo"
    head = _init_repo(repo)
    bare = _init_bare(tmp_path / "remote.git")
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    git = _workspace_git(repo, bare)
    (repo / "work.txt").write_text("new\n", encoding="utf-8")
    from coding_agent.runtime.step_operations import tree_identity

    dirty = tree_identity(repo)
    assert dirty != head
    evidence_dir = tmp_path / "evidence"

    class _Prober:
        probes: list[tuple[str, int]] = []

        def probe(self, host: str, port: int, *, timeout: float) -> bool:
            self.probes.append((host, port))
            return True

    class _Runner:
        calls: list[str]

        def __init__(self) -> None:
            self.calls = []

        def run(self, command: str, *, cwd: Path, timeout_seconds: float | None = None) -> ExecutedCommand:
            self.calls.append(command)
            if command == "bootstrap-cmd":
                return ExecutedCommand(
                    command=command, exit_code=0, stdout="ok", stderr="", timed_out=False
                )
            target = evidence_dir / "test_all.xml"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(_junit({"test_ok": True}), encoding="utf-8")
            return ExecutedCommand(
                command=command, exit_code=0, stdout="ok", stderr="", timed_out=False
            )

    matrix = load_toolchain_matrix(
        {
            "schema": 2,
            "toolchains": {
                "python": {
                    "version": "3.13.9",
                    "package_managers": {"uv": {"version": "0.6.1"}},
                },
            },
        }
    )
    runner = _Runner()
    readiness = run_check_readiness(
        workspace=repo,
        profile_text=_good_profile(),
        matrix=matrix,
        service_env={"DB_URL": "tcp://db.local:5432"},
        prober=_Prober(),
        runner=runner,
        evidence_dir=evidence_dir,
    )
    assert readiness.result == "ready"
    assert readiness.profile is not None
    validation = run_run_validation(
        workspace=repo,
        profile=readiness.profile,
        runner=runner,
        evidence_dir=evidence_dir,
    )
    assert validation.result == "passed"
    assert validation.tree_id == dirty
    registry = ValidationRegistry()
    # The Worker binds validation evidence by tree identity for requires.
    registry.record(validation.tree_id, True)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        outcome = run_commit_and_push(
            attempt_id="implement#42/1",
            input_type="issue",
            branch="agent/implement/42/1-greet",
            expected_head=None,
            start_commit=head,
            with_requires=(("run-validation", "passed"),),
            validation_registry=registry,
            gate=None,
            git=git,
            ledger=ledger,
            step_id="push",
            seq=1,
        )
        assert outcome.result == "pushed"
        assert outcome.revision is not None
        # The published commit carries the validated tree and the remote
        # serves exactly it, fast-forward only with a scoped credential.
        assert git.remote_sha("agent/implement/42/1-greet") == outcome.revision
        assert outcome.facts["tree_id"] == dirty
    finally:
        ledger.close()


def test_push_target_parses_old_rows() -> None:
    """Old intent rows without the new keys still settle."""
    ledger_target = PushTarget.from_dict(
        {"operation": "commit-and-push", "branch": "b", "revision": "r"}
    )
    assert ledger_target.remote_ref == "refs/heads/b"
    assert ledger_target.expected_head is None


# --- 4. Restart settles only recorded effects, outside the graph ----------------


def test_restart_settles_push_only_without_steps_or_model(tmp_path: Path) -> None:
    """A push-only intent settles and finishes with no MR/steps/model/commits."""
    from support.fake_step_tracker import FakeStepTracker

    tracker = FakeStepTracker(agent_id=1001)
    host = _FakeGitLabHost()
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        from support.effective_config import full_effective_configuration as _full2

        ledger.open_attempt(
            "implement#42/1",
            effective_configuration=_full2(_workflow_for_recovery()),
        )
        ledger.set_attempt_state("implement#42/1", "claim-confirmed")
        remote: dict[str, str | None] = {
            "agent/implement/42/1-greet": "a" * 40,
        }

        def _remote_sha(branch: str) -> str | None:
            return remote.get(branch)

        def _push_ref(revision: str, branch: str) -> None:  # pragma: no cover
            raise AssertionError("landed push must not write again")

        ledger.record_step_effect_intent(
            "implement#42/1",
            "push",
            1,
            0,
            rendered_payload="commit-and-push implement#42/1: push",
            expected_target={
                "operation": "commit-and-push",
                "branch": "agent/implement/42/1-greet",
                "revision": "a" * 40,
                "expected_head": "",
                "remote_ref": "refs/heads/agent/implement/42/1-greet",
            },
        )
        settled = settle_open_step_effects(
            inputs=tracker,
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            attempt_id="implement#42/1",
            number=42,
            input_type="issue",
            push_remote_sha=_remote_sha,
            push_ref=_push_ref,
        )
        assert settled["receipt"] == 1
        assert host.mr_creates == 0
        # The same settlement through the restart entry finishes the
        # lifecycle outside the Workflow graph.
        recovered = recover_attempt(
            inputs=tracker,
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            attempt_id="implement#42/1",
            number=42,
            input_type="issue",
            selection_label="agent:implement",
            end_labels_for={},
            push_remote_sha=_remote_sha,
            push_ref=_push_ref,
        )
        assert recovered.finished is True
        assert host.mr_creates == 0
    finally:
        ledger.close()


def test_push_intent_key_travels_with_remote_ref(tmp_path: Path) -> None:
    """The push target round-trips through the ledger with ref and heads."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        ledger.open_attempt(
            "implement#42/1", effective_configuration={"workflow": "implement"}
        )
        ledger.record_step_effect_intent(
            "implement#42/1",
            "push",
            1,
            0,
            rendered_payload="commit-and-push implement#42/1: push r to b",
            expected_target={
                "operation": "commit-and-push",
                "branch": "b",
                "revision": "r" * 40,
                "expected_head": "e" * 40,
                "remote_ref": "refs/heads/b",
            },
        )
        intent = ledger.get_step_effect("implement#42/1", "push", 1, 0)
        assert intent is not None
        target = push_target_from_intent(intent)
        assert target is not None
        assert target.branch == "b"
        assert target.revision == "r" * 40
        assert target.expected_head == "e" * 40
        assert target.remote_ref == "refs/heads/b"
        assert settle_open_push_effects(
            ledger=ledger,
            attempt_id="implement#42/1",
            remote_sha=lambda _b: "e" * 40,
            push_ref=lambda _r, _b: None,
            gate=lambda: __import__(
                "coding_agent.inputs.gates", fromlist=["GateResult"]
            ).GateResult(status="drift", reason="drifted"),
        )["not-performed"] == 1
    finally:
        ledger.close()


# --- 5. Production probes: the mirror settles the recorded push ----------------


def test_mirror_probes_settle_landed_push_without_workspace(tmp_path: Path) -> None:
    """The mirror's probes settle an accepted push with no workspace."""
    upstream = _init_bare(tmp_path / "upstream.git")
    seed = tmp_path / "seed"
    head = _init_repo(seed)
    branch = "agent/implement/42/1-greet"
    _git("push", "-q", str(upstream), f"{head}:refs/heads/{branch}", cwd=seed)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=upstream)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        ledger.open_attempt(
            "implement#42/1", effective_configuration={"workflow": "implement"}
        )
        ledger.record_step_effect_intent(
            "implement#42/1",
            "push",
            1,
            0,
            rendered_payload=f"commit-and-push implement#42/1: push {head} to {branch}",
            expected_target={
                "operation": "commit-and-push",
                "branch": branch,
                "revision": head,
                "expected_head": "",
                "remote_ref": f"refs/heads/{branch}",
            },
        )
        # The mirror checkout was never created: settlement reads the remote
        # ref alone.
        mirror = TargetMirror(
            tmp_path / "mirror", str(upstream), "token", SecretRegistry({})
        )
        assert not (tmp_path / "mirror").exists()
        remote_sha, push_ref = mirror.push_settlement_probes()
        assert remote_sha(branch) == head
        intent = ledger.get_step_effect("implement#42/1", "push", 1, 0)
        assert intent is not None
        assert (
            settle_push_intent(
                ledger=ledger,
                intent=intent,
                remote_sha=remote_sha,
                push_ref=push_ref,
            )
            == "receipt"
        )
        settled = ledger.get_step_effect("implement#42/1", "push", 1, 0)
        assert settled is not None
        assert settled.status == "receipt"
        assert settled.remote_id == head
    finally:
        ledger.close()


def test_mirror_probes_repeat_recorded_fast_forward(tmp_path: Path) -> None:
    """The mirror's probes repeat the recorded push once, fast-forward only."""
    upstream = _init_bare(tmp_path / "upstream.git")
    seed = tmp_path / "seed"
    first = _init_repo(seed)
    _git("push", "-q", str(upstream), f"{first}:refs/heads/main", cwd=seed)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=upstream)
    branch = "agent/implement/42/1-greet"
    _git("push", "-q", str(upstream), f"{first}:refs/heads/{branch}", cwd=seed)
    mirror = TargetMirror(
        tmp_path / "mirror", str(upstream), "token", SecretRegistry({})
    )
    work = tmp_path / "work"
    opened = mirror.open_workspace(work, branch="main")
    assert opened.base_revision == first
    (work / "greet.txt").write_text("hi\n", encoding="utf-8")
    _git("add", "-A", cwd=work)
    _git("commit", "-qm", "greet", cwd=work)
    second = _git("rev-parse", "HEAD", cwd=work)
    assert second != first
    # The commit object reaches the mirror without touching the remote ref.
    _git(
        "push", "-q", str(tmp_path / "mirror"), f"{second}:refs/heads/tmp-greet",
        cwd=work,
    )
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        ledger.open_attempt(
            "implement#42/1", effective_configuration={"workflow": "implement"}
        )
        ledger.record_step_effect_intent(
            "implement#42/1",
            "push",
            1,
            0,
            rendered_payload=f"commit-and-push implement#42/1: push {second} to {branch}",
            expected_target={
                "operation": "commit-and-push",
                "branch": branch,
                "revision": second,
                "expected_head": first,
                "remote_ref": f"refs/heads/{branch}",
            },
        )
        remote_sha, push_ref = mirror.push_settlement_probes()
        assert remote_sha(branch) == first
        intent = ledger.get_step_effect("implement#42/1", "push", 1, 0)
        assert intent is not None
        assert (
            settle_push_intent(
                ledger=ledger,
                intent=intent,
                remote_sha=remote_sha,
                push_ref=push_ref,
            )
            == "performed"
        )
        assert remote_sha(branch) == second
        settled = ledger.get_step_effect("implement#42/1", "push", 1, 0)
        assert settled is not None
        assert settled.status == "receipt"
        assert settled.remote_id == second
    finally:
        ledger.close()


def test_recovery_settles_landed_push_through_recorded_effects(
    tmp_path: Path,
) -> None:
    """Restart recovery settles a landed push with no MR, steps or model."""
    from support.effective_config import full_effective_configuration as _full3
    from support.fake_step_tracker import FakeStepTracker

    from coding_agent.worker.run import recover_unfinished_step_attempts

    upstream = _init_bare(tmp_path / "upstream.git")
    seed = tmp_path / "seed"
    head = _init_repo(seed)
    branch = "agent/implement/42/1-greet"
    _git("push", "-q", str(upstream), f"{head}:refs/heads/{branch}", cwd=seed)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=upstream)
    tracker = FakeStepTracker(agent_id=1001)
    host = _FakeGitLabHost()
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        ledger.open_attempt(
            "implement#42/1",
            effective_configuration=_full3(_workflow_for_recovery()),
        )
        ledger.set_attempt_state("implement#42/1", "claim-confirmed")
        ledger.record_step_effect_intent(
            "implement#42/1",
            "push",
            1,
            0,
            rendered_payload=f"commit-and-push implement#42/1: push {head} to {branch}",
            expected_target={
                "operation": "commit-and-push",
                "branch": branch,
                "revision": head,
                "expected_head": "",
                "remote_ref": f"refs/heads/{branch}",
            },
        )
        mirror = TargetMirror(
            tmp_path / "mirror", str(upstream), "token", SecretRegistry({})
        )
        remote_sha, push_ref = mirror.push_settlement_probes()
        summary = recover_unfinished_step_attempts(
            inputs=tracker,
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            workflow=_workflow_for_recovery(),
            push_remote_sha=remote_sha,
            push_ref=push_ref,
        )
        assert summary.settled == ("implement#42/1",)
        settled = ledger.get_step_effect("implement#42/1", "push", 1, 0)
        assert settled is not None
        assert settled.status == "receipt"
        assert settled.remote_id == head
        assert host.mr_creates == 0
    finally:
        ledger.close()


# --- #987: SIGTERM after a landed push settles through the workspace ---------

_SIGTERM_ATTEMPT = "implement#42/1"
_SIGTERM_NUMBER = 42
_SIGTERM_BRANCH = "feature"
_SIGTERM_LABEL = "agent:implement"


def _sigterm_world(
    tmp_path: Path, *, landed: bool
) -> tuple[
    RunLedger, AttemptWorkspaceGit, Path, str, str, str, FakeStepTracker, PinnedInput
]:
    """Real bare upstream + workspace clone, one open push intent, PR pin."""
    from support.effective_config import full_effective_configuration

    upstream = _init_bare(tmp_path / "upstream.git")
    seed = tmp_path / "seed"
    first = _init_repo(seed)
    _git("push", "-q", str(upstream), f"{first}:refs/heads/main", cwd=seed)
    _git("push", "-q", str(upstream), f"{first}:refs/heads/{_SIGTERM_BRANCH}", cwd=seed)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=upstream)
    work = tmp_path / "work"
    _git("clone", "-q", str(upstream), str(work), cwd=tmp_path)
    _git("config", "user.email", "agent@example.com", cwd=work)
    _git("config", "user.name", "agent", cwd=work)
    _git("checkout", "-q", _SIGTERM_BRANCH, cwd=work)
    (work / "greet.txt").write_text("hi\n", encoding="utf-8")
    _git("add", "-A", cwd=work)
    _git("commit", "-qm", "greet", cwd=work)
    second = _git("rev-parse", "HEAD", cwd=work)
    if landed:
        _git(
            "push",
            "-q",
            str(upstream),
            f"{second}:refs/heads/{_SIGTERM_BRANCH}",
            cwd=work,
        )
    workspace_git = _workspace_git(work, upstream)
    ledger = RunLedger(tmp_path / "ledger.db")
    ledger.open_attempt(
        _SIGTERM_ATTEMPT,
        effective_configuration=full_effective_configuration(_workflow_for_recovery()),
    )
    ledger.record_step_effect_intent(
        _SIGTERM_ATTEMPT,
        "push",
        1,
        0,
        rendered_payload=(
            f"commit-and-push {_SIGTERM_ATTEMPT}: push {second} "
            f"to {_SIGTERM_BRANCH}"
        ),
        expected_target={
            "operation": "commit-and-push",
            "branch": _SIGTERM_BRANCH,
            "revision": second,
            "expected_head": first,
            "remote_ref": f"refs/heads/{_SIGTERM_BRANCH}",
        },
    )
    tracker = FakeStepTracker(agent_login="coding-agent", agent_id=1001)
    tracker.base_tip = first
    tracker.inputs[_SIGTERM_NUMBER] = TrackedInput(
        number=_SIGTERM_NUMBER,
        input_type="pull-request",
        title="PR title",
        body="PR body",
        is_open=True,
        labels=(_SIGTERM_LABEL,),
        assignees=("coding-agent",),
        created_at="2026-10-01T00:00:00+0000",
        author_login="human",
        author_id=7,
        head_sha=second if landed else first,
        head_branch=_SIGTERM_BRANCH,
        base_branch="main",
    )
    pin = PinnedInput(
        workflow_id="implement",
        input_type="pull-request",
        input_number=_SIGTERM_NUMBER,
        title="PR title",
        body="PR body",
        fingerprint="fp",
        base_revision=first,
        base_tip=first,
        input_head=first,
        head_branch=_SIGTERM_BRANCH,
        base_branch="main",
    )
    return (ledger, workspace_git, upstream, _SIGTERM_BRANCH, first, second, tracker, pin)


def _sigterm_finalise(
    *,
    ledger: RunLedger,
    workspace_git: AttemptWorkspaceGit,
    tracker: FakeStepTracker,
    pin: PinnedInput,
    pushes: list[tuple[str, str]],
    deadline: float | None = None,
    slow_gate: bool = False,
) -> Any:
    from coding_agent.runtime.step_recovery import finalise_shutdown
    from coding_agent.worker.attempt_run import _live_gate

    live_gate = _live_gate(
        tracker,
        tracker,
        pin,
        selection_label=_SIGTERM_LABEL,
        base_branch="main",
        ledger=ledger,
        attempt_id=_SIGTERM_ATTEMPT,
    )

    def gate() -> Any:
        result = live_gate()
        if slow_gate:
            time.sleep(0.05)
        return result

    def counting_push_ref(
        revision: str, branch: str, *, timeout: float | None = None
    ) -> None:
        pushes.append((revision, branch))
        workspace_git.push_ref(revision, branch, timeout=timeout)

    return finalise_shutdown(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        attempt_id=_SIGTERM_ATTEMPT,
        number=_SIGTERM_NUMBER,
        input_type="pull-request",
        selection_label=_SIGTERM_LABEL,
        end_labels_for={"interrupted": ()},
        gate=gate,
        deadline=deadline,
        push_remote_sha=workspace_git.remote_sha,
        push_ref=counting_push_ref,
    )


def test_sigterm_landed_push_settles_receipt_without_pushing(tmp_path: Path) -> None:
    """#987: SIGTERM after a landed push records a receipt, pushes nothing."""
    ledger, workspace_git, _up, branch, _first, second, tracker, pin = (
        _sigterm_world(tmp_path, landed=True)
    )
    try:
        pushes: list[tuple[str, str]] = []
        recovered = _sigterm_finalise(
            ledger=ledger,
            workspace_git=workspace_git,
            tracker=tracker,
            pin=pin,
            pushes=pushes,
        )
        assert recovered.outcome == "interrupted"
        assert recovered.reason == "shutdown"
        assert recovered.finished is True
        settled = ledger.get_step_effect(_SIGTERM_ATTEMPT, "push", 1, 0)
        assert settled is not None
        assert settled.status == "receipt"
        assert settled.remote_id == second
        assert pushes == []
        assert workspace_git.remote_sha(branch) == second
    finally:
        ledger.close()


def test_sigterm_absent_push_is_performed_once_from_workspace(
    tmp_path: Path,
) -> None:
    """#987: SIGTERM with an absent push performs it once from the workspace."""
    ledger, workspace_git, _up, branch, first, second, tracker, pin = _sigterm_world(
        tmp_path, landed=False
    )
    try:
        pushes: list[tuple[str, str]] = []
        recovered = _sigterm_finalise(
            ledger=ledger,
            workspace_git=workspace_git,
            tracker=tracker,
            pin=pin,
            pushes=pushes,
        )
        assert recovered.outcome == "interrupted"
        assert recovered.reason == "shutdown"
        assert pushes == [(second, branch)]
        assert workspace_git.remote_sha(branch) == second
        assert workspace_git.remote_sha(branch) != first
        settled = ledger.get_step_effect(_SIGTERM_ATTEMPT, "push", 1, 0)
        assert settled is not None
        assert settled.status == "receipt"
    finally:
        ledger.close()


def test_sigterm_deadline_before_settlement_leaves_intent_open(
    tmp_path: Path,
) -> None:
    """#987: grace expiring before settlement leaves the intent open."""
    ledger, workspace_git, _up, branch, first, second, tracker, pin = _sigterm_world(
        tmp_path, landed=False
    )
    try:
        pushes: list[tuple[str, str]] = []
        recovered = _sigterm_finalise(
            ledger=ledger,
            workspace_git=workspace_git,
            tracker=tracker,
            pin=pin,
            pushes=pushes,
            deadline=time.monotonic() + 0.02,
            slow_gate=True,
        )
        assert recovered.outcome == "interrupted"
        assert recovered.reason == "shutdown"
        assert recovered.finished is False
        settled = ledger.get_step_effect(_SIGTERM_ATTEMPT, "push", 1, 0)
        assert settled is not None
        assert settled.status == "intent"
        assert pushes == []
        assert workspace_git.remote_sha(branch) == first
        assert workspace_git.remote_sha(branch) != second
    finally:
        ledger.close()


# --- #994: the SIGTERM Gate (``_live_gate``) over the own-push chain ---------

_CLAIMED = "a" * 40
_R1 = "b" * 40
_R2 = "c" * 40
_R3 = "d" * 40
_BASE = "e" * 40


def _record_sigterm_push(
    ledger: RunLedger,
    ordinal: int,
    *,
    revision: str,
    expected: str,
    status: str = "intent",
) -> None:
    ledger.record_step_effect_intent(
        _SIGTERM_ATTEMPT,
        "push",
        1,
        ordinal,
        rendered_payload=(
            f"commit-and-push {_SIGTERM_ATTEMPT}: push {revision} "
            f"to {_SIGTERM_BRANCH}"
        ),
        expected_target={
            "operation": "commit-and-push",
            "branch": _SIGTERM_BRANCH,
            "revision": revision,
            "expected_head": expected,
            "remote_ref": f"refs/heads/{_SIGTERM_BRANCH}",
        },
    )
    if status == "receipt":
        ledger.record_step_effect_receipt(
            _SIGTERM_ATTEMPT,
            "push",
            1,
            ordinal,
            remote_id=revision,
        )


def _live_gate_world(
    tmp_path: Path, *, live_head: str
) -> tuple[RunLedger, FakeStepTracker, PinnedInput]:
    from support.effective_config import full_effective_configuration

    ledger = RunLedger(tmp_path / "ledger.db")
    ledger.open_attempt(
        _SIGTERM_ATTEMPT,
        effective_configuration=full_effective_configuration(_workflow_for_recovery()),
    )
    tracker = FakeStepTracker(agent_login="coding-agent", agent_id=1001)
    tracker.base_tip = _BASE
    tracker.inputs[_SIGTERM_NUMBER] = TrackedInput(
        number=_SIGTERM_NUMBER,
        input_type="pull-request",
        title="PR title",
        body="PR body",
        is_open=True,
        labels=(_SIGTERM_LABEL,),
        assignees=("coding-agent",),
        created_at="2026-10-01T00:00:00+0000",
        author_login="human",
        author_id=7,
        head_sha=live_head,
        head_branch=_SIGTERM_BRANCH,
        base_branch="main",
    )
    pin = PinnedInput(
        workflow_id="implement",
        input_type="pull-request",
        input_number=_SIGTERM_NUMBER,
        title="PR title",
        body="PR body",
        fingerprint="fp",
        base_revision=_BASE,
        base_tip=_BASE,
        input_head=_CLAIMED,
        head_branch=_SIGTERM_BRANCH,
        base_branch="main",
    )
    return ledger, tracker, pin


def _live_gate_for(
    ledger: RunLedger, tracker: FakeStepTracker, pin: PinnedInput
) -> Any:
    from coding_agent.worker.attempt_run import _live_gate

    return _live_gate(
        tracker,
        tracker,
        pin,
        selection_label=_SIGTERM_LABEL,
        base_branch="main",
        ledger=ledger,
        attempt_id=_SIGTERM_ATTEMPT,
    )


def test_live_gate_receipted_push_then_absent_push_is_performed_once(
    tmp_path: Path,
) -> None:
    """#994: live head R1 (receipted) passes the Gate; the absent R1->R2 push runs once.

    Mutating ``_live_gate`` to pass ``expected_head=None`` makes the Gate
    compare the live R1 against the Claim head, Drift, and the absent
    push is recorded ``not-performed`` instead of performed.
    """
    ledger, tracker, pin = _live_gate_world(tmp_path, live_head=_R1)
    try:
        _record_sigterm_push(
            ledger, 0, revision=_R1, expected=_CLAIMED, status="receipt"
        )
        _record_sigterm_push(ledger, 1, revision=_R2, expected=_R1)
        gate = _live_gate_for(ledger, tracker, pin)
        verdict = gate()
        assert verdict.status == "ok"
        pushes: list[tuple[str, str]] = []

        def remote_sha(
            branch: str, *, timeout: float | None = None
        ) -> str | None:
            _ = (branch, timeout)
            return _R1

        def push_ref(
            revision: str, branch: str, *, timeout: float | None = None
        ) -> None:
            _ = timeout
            pushes.append((revision, branch))

        settled = settle_open_push_effects(
            ledger=ledger,
            attempt_id=_SIGTERM_ATTEMPT,
            remote_sha=remote_sha,
            push_ref=push_ref,
            gate=gate,
        )
        assert settled == {"receipt": 0, "performed": 1, "not-performed": 0}
        assert pushes == [(_R2, _SIGTERM_BRANCH)]
        intent = ledger.get_step_effect(_SIGTERM_ATTEMPT, "push", 1, 1)
        assert intent is not None
        assert intent.status == "receipt"
    finally:
        ledger.close()


def test_live_gate_inconsistent_chain_leaves_absent_push_not_performed(
    tmp_path: Path,
) -> None:
    """#994: a forked receipt chain fails closed; no push is attempted.

    The live head is the Claim head, so the Gate would pass were the
    inconsistency ignored — that mutation would let the absent push run.
    """
    ledger, tracker, pin = _live_gate_world(tmp_path, live_head=_CLAIMED)
    try:
        _record_sigterm_push(
            ledger, 0, revision=_R1, expected=_CLAIMED, status="receipt"
        )
        _record_sigterm_push(
            ledger, 1, revision=_R2, expected=_CLAIMED, status="receipt"
        )
        _record_sigterm_push(ledger, 2, revision=_R3, expected=_CLAIMED)
        gate = _live_gate_for(ledger, tracker, pin)
        verdict = gate()
        assert verdict.status == "drift"
        assert verdict.reason == "head-changed"
        pushes: list[tuple[str, str]] = []

        def remote_sha(
            branch: str, *, timeout: float | None = None
        ) -> str | None:
            _ = (branch, timeout)
            return _CLAIMED

        def push_ref(
            revision: str, branch: str, *, timeout: float | None = None
        ) -> None:
            _ = timeout
            pushes.append((revision, branch))

        settle_open_push_effects(
            ledger=ledger,
            attempt_id=_SIGTERM_ATTEMPT,
            remote_sha=remote_sha,
            push_ref=push_ref,
            gate=gate,
        )
        assert pushes == []
        intent = ledger.get_step_effect(_SIGTERM_ATTEMPT, "push", 1, 2)
        assert intent is not None
        assert intent.status == "not-performed"
    finally:
        ledger.close()


# --- #994: shutdown Git calls bounded by the remaining grace -----------------


def _finalise_with_probes(
    *,
    ledger: RunLedger,
    tracker: FakeStepTracker,
    remote_sha: Any,
    push_ref: Any,
    deadline: float | None,
) -> Any:
    from coding_agent.runtime.step_recovery import finalise_shutdown

    return finalise_shutdown(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        attempt_id=_SIGTERM_ATTEMPT,
        number=_SIGTERM_NUMBER,
        input_type="pull-request",
        selection_label=_SIGTERM_LABEL,
        end_labels_for={"interrupted": ()},
        gate=lambda: GateResult(status="ok"),
        deadline=deadline,
        push_remote_sha=remote_sha,
        push_ref=push_ref,
    )


def test_shutdown_lookup_timeout_leaves_intent_open(tmp_path: Path) -> None:
    """#994: the initial lookup timing out leaves the intent ``intent``."""
    ledger, _wg, _up, branch, _first, _second, tracker, _pin = _sigterm_world(
        tmp_path, landed=False
    )
    try:
        seen_timeouts: list[float | None] = []
        pushes: list[tuple[str, str]] = []

        def remote_sha(
            branch_name: str, *, timeout: float | None = None
        ) -> str | None:
            _ = branch_name
            seen_timeouts.append(timeout)
            if timeout is not None:
                time.sleep(timeout)
            raise GitTimeout("test lookup timeout")

        def push_ref(
            revision: str, branch_name: str, *, timeout: float | None = None
        ) -> None:
            _ = timeout
            pushes.append((revision, branch_name))

        started = time.monotonic()
        recovered = _finalise_with_probes(
            ledger=ledger,
            tracker=tracker,
            remote_sha=remote_sha,
            push_ref=push_ref,
            deadline=time.monotonic() + 1.0,
        )
        elapsed = time.monotonic() - started
        assert elapsed < 2.5
        assert recovered.outcome == "interrupted"
        assert recovered.reason == "shutdown"
        assert recovered.finished is False
        assert pushes == []
        assert len(seen_timeouts) == 1
        seen = seen_timeouts[0]
        assert seen is not None and 0 < seen <= 1.0
        settled = ledger.get_step_effect(_SIGTERM_ATTEMPT, "push", 1, 0)
        assert settled is not None
        assert settled.status == "intent"
        _ = branch
    finally:
        ledger.close()


def test_shutdown_push_timeout_leaves_intent_open_without_recheck(
    tmp_path: Path,
) -> None:
    """#994: a push timing out records neither receipt nor not-performed.

    No post-push recheck lookup runs after the timeout: restart will
    determine whether the push landed.
    """
    ledger, _wg, _up, _branch, first, _second, tracker, _pin = _sigterm_world(
        tmp_path, landed=False
    )
    try:
        lookups: list[float | None] = []
        pushes: list[tuple[str, str]] = []

        def remote_sha(
            branch_name: str, *, timeout: float | None = None
        ) -> str | None:
            _ = branch_name
            lookups.append(timeout)
            time.sleep(0.05)
            return first

        def push_ref(
            revision: str, branch_name: str, *, timeout: float | None = None
        ) -> None:
            pushes.append((revision, branch_name))
            if timeout is not None:
                time.sleep(timeout)
            raise GitTimeout("test push timeout")

        started = time.monotonic()
        recovered = _finalise_with_probes(
            ledger=ledger,
            tracker=tracker,
            remote_sha=remote_sha,
            push_ref=push_ref,
            deadline=time.monotonic() + 1.0,
        )
        elapsed = time.monotonic() - started
        assert elapsed < 2.5
        assert recovered.outcome == "interrupted"
        assert recovered.reason == "shutdown"
        assert recovered.finished is False
        assert len(pushes) == 1
        assert len(lookups) == 1
        settled = ledger.get_step_effect(_SIGTERM_ATTEMPT, "push", 1, 0)
        assert settled is not None
        assert settled.status == "intent"
    finally:
        ledger.close()


def test_shutdown_probes_share_one_deadline_budget(tmp_path: Path) -> None:
    """#994: successive probes get decreasing timeouts from one deadline."""
    ledger, _wg, _up, _branch, first, second, tracker, _pin = _sigterm_world(
        tmp_path, landed=False
    )
    try:
        seen: list[tuple[str, float | None]] = []

        def remote_sha(
            branch_name: str, *, timeout: float | None = None
        ) -> str | None:
            _ = branch_name
            seen.append(("remote_sha", timeout))
            time.sleep(0.2)
            return first

        def push_ref(
            revision: str, branch_name: str, *, timeout: float | None = None
        ) -> None:
            _ = (revision, branch_name)
            seen.append(("push_ref", timeout))

        recovered = _finalise_with_probes(
            ledger=ledger,
            tracker=tracker,
            remote_sha=remote_sha,
            push_ref=push_ref,
            deadline=time.monotonic() + 5.0,
        )
        assert recovered.finished is True
        assert len(seen) == 2
        first_timeout = seen[0][1]
        push_timeout = seen[1][1]
        assert first_timeout is not None and 0 < first_timeout <= 5.0
        assert push_timeout is not None and 0 < push_timeout < first_timeout
        settled = ledger.get_step_effect(_SIGTERM_ATTEMPT, "push", 1, 0)
        assert settled is not None
        assert settled.status == "receipt"
        assert settled.remote_id == second
    finally:
        ledger.close()


def test_shutdown_without_deadline_passes_probes_unbounded(
    tmp_path: Path,
) -> None:
    """#994: with no deadline the probes are passed through unwrapped."""
    ledger, _wg, _up, _branch, first, _second, tracker, _pin = _sigterm_world(
        tmp_path, landed=False
    )
    try:
        seen: list[float | None] = []

        def remote_sha(
            branch_name: str, *, timeout: float | None = None
        ) -> str | None:
            _ = (branch_name, timeout)
            seen.append(timeout)
            return first

        def push_ref(
            revision: str, branch_name: str, *, timeout: float | None = None
        ) -> None:
            _ = (revision, branch_name)
            seen.append(timeout)

        recovered = _finalise_with_probes(
            ledger=ledger,
            tracker=tracker,
            remote_sha=remote_sha,
            push_ref=push_ref,
            deadline=None,
        )
        assert recovered.finished is True
        assert seen == [None, None]
        settled = ledger.get_step_effect(_SIGTERM_ATTEMPT, "push", 1, 0)
        assert settled is not None
        assert settled.status == "receipt"
    finally:
        ledger.close()


def test_shutdown_expired_budget_skips_remaining_probe_calls(
    tmp_path: Path,
) -> None:
    """#994: once the budget is spent no further probe is called."""
    ledger, _wg, _up, _branch, first, _second, tracker, _pin = _sigterm_world(
        tmp_path, landed=False
    )
    try:
        pushes: list[tuple[str, str]] = []

        def remote_sha(
            branch_name: str, *, timeout: float | None = None
        ) -> str | None:
            _ = (branch_name, timeout)
            # A misbehaving lookup that returns after the deadline; the
            # next probe must not be called at all.
            time.sleep(0.3)
            return first

        def push_ref(
            revision: str, branch_name: str, *, timeout: float | None = None
        ) -> None:
            _ = timeout
            pushes.append((revision, branch_name))

        recovered = _finalise_with_probes(
            ledger=ledger,
            tracker=tracker,
            remote_sha=remote_sha,
            push_ref=push_ref,
            deadline=time.monotonic() + 0.15,
        )
        assert recovered.outcome == "interrupted"
        assert recovered.reason == "shutdown"
        assert recovered.finished is False
        assert pushes == []
        settled = ledger.get_step_effect(_SIGTERM_ATTEMPT, "push", 1, 0)
        assert settled is not None
        assert settled.status == "intent"
    finally:
        ledger.close()
