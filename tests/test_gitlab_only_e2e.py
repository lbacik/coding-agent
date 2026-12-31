"""End-to-end GitLab-only run on a simulated GitLab (issue #883).

Acceptance: an issue runs from selection to a ready merge request and
finalisation through the real ports (``GitLabTracker`` and
``GitLabCodeHost`` over the stateful fake client in
``tests/support/fake_gitlab.py``, real git against a bare remote), and
the same run repeats with an interruption after the Claim write, the
push, the merge-request create and the finalisation note. Each
interruption settles from the recorded intent / marker on restart and
repeats no external write: exactly one merge-request POST, one
terminal note, the issue labels/assignee finalised, and the issue
itself never closed (the ready MR description carries ``Closes #30``
plus the Attempt Marker, so GitLab closes it on merge, not the Worker).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2.11/§18
(the GitLab-only arrangement), §5–§6 (Claim), §10.2–§10.5
(commit-and-push, open-pull-request), §14–§16 (intents, receipts,
restart settlement) and §15.3 (finalisation).
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from support.agent_step_deps import (
    FakeCommandRunner,
    make_agent_step_deps,
    make_attempt,
    make_budgets,
)
from support.effective_config import full_effective_configuration
from support.fake_gitlab import (
    AGENT_ID,
    AGENT_LOGIN,
    BOT_ID,
    HUMAN_ID,
    HUMAN_LOGIN,
    FakeGitLabClient,
    make_gitlab_code_host,
    make_gitlab_tracker,
    seeded_gitlab_client,
    user_payload,
)
from support.scripted_model import ScriptedModel
from support.workflow_config import load_config
from test_gitlab_only import _ops_guide_merge_example

from coding_agent.identity.commit_identity import attempt_branch_name
from coding_agent.inputs.claim import (
    ClaimConfig,
    ConfirmedClaim,
    ReleasedClaim,
    attempt_claim,
    claim_marker_for,
    recover_unconfirmed_claim,
    sweep_and_claim,
    terminal_marker_for,
)
from coding_agent.inputs.gates import GateResult
from coding_agent.inputs.gitlab_tracker import find_gitlab_quick_action
from coding_agent.inputs.port import CiActionsJob
from coding_agent.inputs.resume import ResumeConfig
from coding_agent.ledger.records import AttemptPin
from coding_agent.ledger.store import RunLedger
from coding_agent.profile.services import SocketServiceProber
from coding_agent.profile.toolchain import load_toolchain_matrix
from coding_agent.runtime.ci_resume import CiResumeRecord, parse_ci_resume_block
from coding_agent.runtime.ci_status import read_ci_result
from coding_agent.runtime.graph.step_executor import ProductionStepExecutor
from coding_agent.runtime.graph.step_tools import REPORT_TOOL_NAME
from coding_agent.runtime.graph.workflow_graph import WorkflowResult, run_workflow
from coding_agent.runtime.push_settlement import settle_push_intent
from coding_agent.runtime.step_finalisation import (
    FinalisationTarget,
    WorkflowEnded,
    finish_attempt,
    perform_terminal_writes,
    render_terminal_comment,
    terminal_writes_for_outcome,
)
from coding_agent.runtime.step_operations import (
    LocalOperationRunner,
    ValidationRegistry,
    run_commit_and_push,
)
from coding_agent.runtime.step_publication import (
    ClaimedRevision,
    PublicationContext,
    PullRequestBranches,
    run_open_pull_request,
    run_post_comment,
)
from coding_agent.runtime.step_recovery import settle_step_effect
from coding_agent.runtime.workspace_git import AttemptWorkspaceGit, BareRepoRemote
from coding_agent.worker.attempt_run import _decide_live_ci_resume
from coding_agent.workflow.schema import (
    Agent,
    AttemptCeiling,
    CiResumeConfig,
    InputDecl,
    RouteTarget,
    Workflow,
    WorkflowStep,
)

LABEL = "agent:implement"
NUMBER = 30
HUMAN2_ID = 8
HUMAN2_LOGIN = "human-two"
T_ADD_BOT = "2026-09-01T00:00:00Z"
T_REMOVE = "2026-09-15T00:00:00Z"
T_ADD_HUMAN = "2026-10-01T00:00:00Z"
DOCUMENT = "Add the greeting file."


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


def _init_bare(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "--bare", cwd=path)
    return path


def _workspace_git(repo: Path, bare: Path) -> AttemptWorkspaceGit:
    return AttemptWorkspaceGit(
        repo,
        AGENT_LOGIN,
        f"{AGENT_ID}+{AGENT_LOGIN}@users.noreply.github.com",
        BareRepoRemote(repo, bare),
    )


def _event(
    event_id: int,
    action: str,
    user_id: int,
    username: str,
    created_at: str,
    *,
    label: str = LABEL,
) -> dict[str, Any]:
    return {
        "id": event_id,
        "action": action,
        "label": {"name": label},
        "user": {"id": user_id, "username": username},
        "created_at": created_at,
    }


def _claimable_client() -> FakeGitLabClient:
    """The seeded project with issue 30 claimable: no assignee, no notes."""
    client = seeded_gitlab_client()
    client.users[HUMAN2_ID] = user_payload(HUMAN2_ID, HUMAN2_LOGIN)
    issue = client.issues[NUMBER]
    issue["assignees"] = []
    issue["labels"] = [LABEL]
    client.notes[NUMBER] = []
    client.links[NUMBER] = []
    client.merge_requests = {}
    client.label_events[NUMBER] = [
        _event(1, "add", BOT_ID, "some-bot", T_ADD_BOT),
        _event(2, "remove", HUMAN_ID, HUMAN_LOGIN, T_REMOVE),
        _event(3, "add", HUMAN_ID, HUMAN_LOGIN, T_ADD_HUMAN),
    ]
    client.calls.clear()
    return client


@dataclass
class _World:
    client: FakeGitLabClient
    tracker: Any
    code_host: Any
    ledger: RunLedger
    repo: Path
    bare: Path
    git: AttemptWorkspaceGit
    base: str


def _world(tmp_path: Path) -> _World:
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    bare = _init_bare(tmp_path / "remote.git")
    _git("push", "-q", str(bare), f"{base}:refs/heads/main", cwd=repo)
    client = _claimable_client()
    client.branches = {"main": base}
    client.mr_sha = base
    return _World(
        client=client,
        tracker=make_gitlab_tracker(client),
        code_host=make_gitlab_code_host(client),
        ledger=RunLedger(tmp_path / "ledger.db"),
        repo=repo,
        bare=bare,
        git=_workspace_git(repo, bare),
        base=base,
    )


def _claim_config() -> ClaimConfig:
    return ClaimConfig(
        workflow_id="implement",
        input_type="issue",
        selection_label=LABEL,
        base_branch="main",
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
        effective_configuration={"workflow": "implement"},
    )


def _attempt_number(attempt_id: str) -> int:
    return int(attempt_id.rsplit("/", 1)[1])


def _branch(attempt_id: str) -> str:
    return attempt_branch_name(NUMBER, _attempt_number(attempt_id), "a title")


def _interrupt_after(obj: Any, name: str) -> Any:
    """Wrap ``obj.name`` to raise after its write lands; return the original."""
    original = getattr(obj, name)

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        _ = original(*args, **kwargs)
        raise RuntimeError("interrupted after the write, before its receipt")

    setattr(obj, name, wrapper)
    return original


# --- chain stages -------------------------------------------------------------


def _claim(world: _World) -> ConfirmedClaim:
    claimed = sweep_and_claim(
        world.tracker, world.code_host, world.ledger, _claim_config()
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.pin.base_revision == world.base
    return claimed


def _push(world: _World, claimed: ConfirmedClaim) -> str:
    (world.repo / "greeting.txt").write_text("hello\n", encoding="utf-8")
    outcome = run_commit_and_push(
        attempt_id=claimed.attempt_id,
        input_type="issue",
        branch=_branch(claimed.attempt_id),
        expected_head=None,
        start_commit=world.base,
        with_requires=(),
        validation_registry=ValidationRegistry(),
        gate=None,
        git=world.git,
        ledger=world.ledger,
        step_id="push",
        seq=1,
    )
    assert outcome.result == "pushed", outcome.detail
    assert outcome.revision is not None
    world.client.branches[_branch(claimed.attempt_id)] = outcome.revision
    world.client.mr_sha = outcome.revision
    return outcome.revision


def _open_mr(world: _World, claimed: ConfirmedClaim, revision: str) -> Any:
    if not world.ledger.has_attempt(claimed.attempt_id):
        world.ledger.open_attempt(
            claimed.attempt_id, effective_configuration={"workflow": "implement"}
        )
    world.ledger.open_step_execution(claimed.attempt_id, "process", 1)
    world.ledger.end_step_execution(
        claimed.attempt_id, "process", 1, result="done", payload={"document": DOCUMENT}
    )

    def gate() -> GateResult:
        return GateResult(status="ok", reason="")

    return run_open_pull_request(
        context=PublicationContext(
            attempt_id=claimed.attempt_id,
            workflow_id="implement",
            input_number=NUMBER,
            config_digest="cfg-digest-883",
            inputs=world.tracker,
            code_host=world.code_host,
            with_body="process.done.document",
            with_requires=(),
            validation_registry=ValidationRegistry(),
            gate=gate,
            claim_active=True,
            ledger=world.ledger,
            step_id="open-pr",
            seq=1,
        ),
        git=world.git,
        issue_title="a title",
        branches=PullRequestBranches(
            attempt_branch=_branch(claimed.attempt_id),
            base_branch="main",
            base_revision=world.base,
        ),
        claimed=ClaimedRevision(),
        draft=False,
    )


def _finalise(world: _World, claimed: ConfirmedClaim) -> None:
    body = render_terminal_comment(
        attempt_id=claimed.attempt_id,
        outcome="completed",
        marker_text=world.tracker.format_marker(
            terminal_marker_for(claimed.attempt_id)
        ),
        detail="Done.",
    )
    perform_terminal_writes(
        inputs=world.tracker,
        code_host=world.code_host,
        ledger=world.ledger,
        attempt_id=claimed.attempt_id,
        number=NUMBER,
        input_type="issue",
        selection_label=LABEL,
        end_labels=("agent:done",),
        comment_body=body,
        writes=terminal_writes_for_outcome(),
    )


def _assert_finished(world: _World, claimed: ConfirmedClaim, revision: str) -> None:
    client = world.client
    # Exactly one ready MR, opened from the pushed revision, carrying the
    # closing reference and the Attempt Marker; never a draft.
    assert len(client.merge_requests) == 1
    mr = next(iter(client.merge_requests.values()))
    assert mr["source_branch"] == _branch(claimed.attempt_id)
    assert mr["target_branch"] == "main"
    assert mr["state"] == "opened"
    assert mr["draft"] is False
    assert mr["sha"] == revision
    assert f"Closes #{NUMBER}" in mr["description"]
    assert claimed.attempt_id in mr["description"]
    mr_posts = [
        call
        for call in client.calls
        if call.startswith("POST ") and "merge_requests" in call
    ]
    assert len(mr_posts) == 1
    # Finalisation: end label on, Selection Label off, assignee released,
    # the issue itself still open, and exactly one terminal note.
    issue = client.issues[NUMBER]
    assert issue["state"] == "opened"
    assert LABEL not in issue["labels"]
    assert "agent:done" in issue["labels"]
    assert [entry["id"] for entry in issue["assignees"]] == []
    terminal_notes = [
        note for note in client.notes[NUMBER] if "kind=terminal" in note["body"]
    ]
    assert len(terminal_notes) == 1
    # The push landed exactly once on the bare remote.
    assert world.git.remote_sha(_branch(claimed.attempt_id)) == revision


# --- the runs -------------------------------------------------------------------


def test_gitlab_only_end_to_end_ready_merge_request(tmp_path: Path) -> None:
    """Selection -> Claim -> push -> ready MR -> finalisation, no repeats."""
    world = _world(tmp_path)
    try:
        claimed = _claim(world)
        revision = _push(world, claimed)
        outcome = _open_mr(world, claimed, revision)
        assert outcome.result == "opened", outcome.detail
        _finalise(world, claimed)
        _assert_finished(world, claimed, revision)
    finally:
        world.ledger.close()


def test_gitlab_only_e2e_interrupted_after_claim_write_recovers(
    tmp_path: Path,
) -> None:
    """Interrupt after the assignment lands: release, re-claim, finish once."""
    world = _world(tmp_path)
    try:
        candidate = world.tracker.fetch_input(NUMBER, "issue")
        original = _interrupt_after(world.tracker, "assign_input")
        with pytest.raises(RuntimeError, match="interrupted"):
            attempt_claim(
                world.tracker,
                world.code_host,
                world.ledger,
                _claim_config(),
                candidate,
                identity_mode="dedicated",
            )
        world.tracker.assign_input = original
        assert [e["id"] for e in world.client.issues[NUMBER]["assignees"]] == [
            AGENT_ID
        ]
        recover_unconfirmed_claim(
            world.tracker, world.ledger, "implement#30/1", NUMBER, "issue"
        )
        assert world.ledger.get_attempt("implement#30/1").state == "released"
        assert [e["id"] for e in world.client.issues[NUMBER]["assignees"]] == []

        claimed = _claim(world)
        revision = _push(world, claimed)
        outcome = _open_mr(world, claimed, revision)
        assert outcome.result == "opened", outcome.detail
        _finalise(world, claimed)
        _assert_finished(world, claimed, revision)
    finally:
        world.ledger.close()


def test_gitlab_only_e2e_interrupted_after_push_recovers(tmp_path: Path) -> None:
    """Interrupt after the push lands: settle the intent, push nothing twice."""
    world = _world(tmp_path)
    try:
        claimed = _claim(world)
        (world.repo / "greeting.txt").write_text("hello\n", encoding="utf-8")
        branch = _branch(claimed.attempt_id)
        original = world.git.push_issue_branch

        def interrupting_push(name: str) -> None:
            original(name)
            raise RuntimeError("interrupted after the push, before its receipt")

        world.git.push_issue_branch = interrupting_push  # type: ignore[assignment]
        outcome = run_commit_and_push(
            attempt_id=claimed.attempt_id,
            input_type="issue",
            branch=branch,
            expected_head=None,
            start_commit=world.base,
            with_requires=(),
            validation_registry=ValidationRegistry(),
            gate=None,
            git=world.git,
            ledger=world.ledger,
            step_id="push",
            seq=1,
        )
        world.git.push_issue_branch = original  # type: ignore[method-assign]
        assert outcome.result == "error", outcome.detail
        landed = world.git.remote_sha(branch)
        assert landed is not None and landed != world.base
        intent = world.ledger.get_step_effect(claimed.attempt_id, "push", 1, 0)
        assert intent is not None
        assert intent.status == "intent"

        bare_remote = BareRepoRemote(world.repo, world.bare)
        settled = settle_push_intent(
            ledger=world.ledger,
            intent=intent,
            remote_sha=bare_remote.remote_sha,
            push_ref=bare_remote.push_ref,
        )
        assert settled == "receipt"
        # Nothing was re-pushed: the bare ref still serves the landed SHA.
        assert world.git.remote_sha(branch) == landed

        world.client.branches[branch] = landed
        world.client.mr_sha = landed
        mr_outcome = _open_mr(world, claimed, landed)
        assert mr_outcome.result == "opened", mr_outcome.detail
        _finalise(world, claimed)
        _assert_finished(world, claimed, landed)
    finally:
        world.ledger.close()


class _ProcessLoss(BaseException):
    """A process death between the write landing and its receipt.

    A ``BaseException`` on purpose: the handlers along the chain catch
    ``Exception`` only, so — like a killed Worker — it leaves the
    recorded Effect Intent unsettled for restart settlement.
    """


def test_gitlab_only_e2e_interrupted_after_mr_create_recovers(
    tmp_path: Path,
) -> None:
    """Interrupt after the MR POST lands: settle by marker, POST once only."""
    world = _world(tmp_path)
    try:
        claimed = _claim(world)
        revision = _push(world, claimed)

        original_request = world.client.request

        def interrupting_request(method: str, path: str, **kwargs: Any) -> Any:
            result = original_request(method, path, **kwargs)
            if method == "POST" and "merge_requests" in path:
                raise _ProcessLoss("create response lost with the process")
            return result

        world.client.request = interrupting_request  # type: ignore[method-assign]
        try:
            with pytest.raises(_ProcessLoss):
                _open_mr(world, claimed, revision)
        finally:
            world.client.request = original_request  # type: ignore[method-assign]
        # The write landed exactly once before the interruption, and the
        # intent it was recorded under is still unsettled.
        assert len(world.client.merge_requests) == 1
        intent = world.ledger.get_step_effect(claimed.attempt_id, "open-pr", 1, 0)
        assert intent is not None
        assert intent.status == "intent"
        settled = settle_step_effect(
            inputs=world.tracker,
            code_host=world.code_host,
            ledger=world.ledger,
            intent=intent,
            number=NUMBER,
            input_type="issue",
        )
        assert settled == "receipt"

        _finalise(world, claimed)
        _assert_finished(world, claimed, revision)
    finally:
        world.ledger.close()


def test_gitlab_only_e2e_interrupted_after_finalisation_note_recovers(
    tmp_path: Path,
) -> None:
    """Interrupt after the terminal note lands: restart repeats no write."""
    world = _world(tmp_path)
    try:
        claimed = _claim(world)
        revision = _push(world, claimed)
        outcome = _open_mr(world, claimed, revision)
        assert outcome.result == "opened", outcome.detail

        original = _interrupt_after(world.tracker, "post_comment")
        with pytest.raises(RuntimeError, match="interrupted"):
            _finalise(world, claimed)
        world.tracker.post_comment = original

        _finalise(world, claimed)
        _assert_finished(world, claimed, revision)
    finally:
        world.ledger.close()


# --- CI Resume offer publication on the MR (#948) ------------------------------

MR_NUMBER = 31
MR_ATTEMPT = "review#31/1"
MR_HEAD = "a" * 40
MR_TIP = "t" * 40
MR_SELECTION_LABEL = "agent:review"
MR_RESUME_LABEL = "ci:resume"


def _resume_workflow() -> Workflow:
    """A pull-request Workflow whose CI read ends unfinished while pending."""
    return Workflow(
        id="review",
        model="sonnet",
        input=InputDecl(type="pull-request", label=MR_SELECTION_LABEL),
        ceiling=AttemptCeiling(
            cost_usd=20,
            effective_tokens=1000,
            tool_calls=10,
            wall_clock_minutes=5,
        ),
        start="ci",
        defaults_routes={
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
        },
        steps={
            "ci": WorkflowStep(
                id="ci",
                operation="read-ci-status",
                max_executions=1,
                routes={
                    "red": RouteTarget(end="failed"),
                    "green": RouteTarget(end="completed"),
                    "pending": RouteTarget(end="unfinished"),
                    "none": RouteTarget(end="unfinished"),
                },
            ),
        },
        outcomes={"unfinished": ("ready-for-human",)},
        ci_resume=CiResumeConfig(
            max_resumes=2, label=MR_RESUME_LABEL, entry="ci"
        ),
    )


def _resume_world(tmp_path: Path) -> tuple[FakeGitLabClient, Any, RunLedger]:
    """MR 31 at the pushed head, one running CI job, and its Attempt pin."""
    client = seeded_gitlab_client()
    mr = client.merge_requests[MR_NUMBER]
    mr["sha"] = MR_HEAD
    mr["labels"] = [MR_SELECTION_LABEL]
    mr["assignees"] = [{"id": AGENT_ID, "username": AGENT_LOGIN}]
    mr["detailed_merge_status"] = "mergeable"
    client.branches = {"main": MR_TIP}
    client.mr_notes[MR_NUMBER] = []
    client.pipelines = [
        {"id": 11, "sha": MR_HEAD, "source": "push", "status": "running"}
    ]
    client.pipeline_jobs = {
        11: [
            {
                "id": 1,
                "name": "test",
                "status": "running",
                "allow_failure": False,
                "web_url": "https://gitlab.example.test/jobs/1",
                "pipeline": {"id": 11},
            }
        ]
    }
    host = make_gitlab_code_host(client)
    ledger = RunLedger(tmp_path / "ledger.db")
    workflow = _resume_workflow()
    ledger.open_attempt(
        MR_ATTEMPT, effective_configuration=full_effective_configuration(workflow)
    )
    ledger.record_attempt_pin(
        AttemptPin(
            attempt_id=MR_ATTEMPT,
            workflow_id="review",
            input_type="pull-request",
            input_number=MR_NUMBER,
            title="a pull title",
            body="a pull body",
            fingerprint="fp",
            base_revision=MR_TIP,
            base_tip=MR_TIP,
            input_head=MR_HEAD,
            head_branch="feature",
            base_branch="main",
            selection_actor="alice",
            selection_actor_id=42,
            selection_actor_type="User",
            selection_actor_at="2026-11-01T00:00:00Z",
            identity_mode="dedicated",
        )
    )
    # The push receipt: this Attempt landed MR_HEAD on its branch.
    ledger.record_step_effect_intent(
        MR_ATTEMPT,
        "push",
        1,
        0,
        rendered_payload="push",
        expected_target={
            "operation": "commit-and-push",
            "branch": "feature",
            "revision": MR_HEAD,
        },
    )
    ledger.record_step_effect_receipt(MR_ATTEMPT, "push", 1, 0, remote_id=MR_HEAD)
    client.calls.clear()
    return client, host, ledger


def _live_offer(ledger: RunLedger) -> CiResumeRecord:
    """The live offer decision for the pending read on the pushed head."""
    result = WorkflowResult(
        attempt_id=MR_ATTEMPT,
        outcome="unfinished",
        reason="ci pending",
        ending_step="ci",
        step_result="pending",
        workflow_end="unfinished",
        ended=True,
    )
    record = _decide_live_ci_resume(
        ledger=ledger,
        workflow=_resume_workflow(),
        result=result,
        number=MR_NUMBER,
        attempt_branch="feature",
    )
    assert isinstance(record, CiResumeRecord), record
    return record


def _finish_offer(host: Any, ledger: RunLedger, record: CiResumeRecord) -> Any:
    return finish_attempt(
        inputs=host.pull_requests,
        code_host=host,
        ledger=ledger,
        attempt_id=MR_ATTEMPT,
        target=FinalisationTarget(
            number=MR_NUMBER,
            input_type="pull-request",
            selection_label=MR_SELECTION_LABEL,
        ),
        decision=WorkflowEnded(
            category="unfinished",
            reason="ci pending",
            ending_step="ci",
            step_result="pending",
            workflow_end="unfinished",
        ),
        end_labels_for={"unfinished": ("ready-for-human",)},
        resume=record,
    )


def _assert_offer_on_mr(client: FakeGitLabClient) -> None:
    notes = client.mr_notes[MR_NUMBER]
    terminal = [note for note in notes if "kind=terminal" in note["body"]]
    assert len(terminal) == 1
    assert "ci-resume-record v1" in terminal[0]["body"]
    assert MR_HEAD in terminal[0]["body"]
    parsed = parse_ci_resume_block(terminal[0]["body"])
    assert parsed is not None
    assert parsed.head_sha == MR_HEAD
    assert parsed.used == 0
    assert parsed.limit == 2
    labels = client.merge_requests[MR_NUMBER]["labels"]
    assert MR_RESUME_LABEL in labels
    assert MR_SELECTION_LABEL not in labels
    assert "ready-for-human" not in labels
    # No offer note ever reaches an issue: issue notes stay untouched.
    for issue_notes in client.notes.values():
        assert all("ci-resume-record" not in note["body"] for note in issue_notes)
    assert client.issues[NUMBER]["state"] == "opened"


def test_gitlab_only_resume_offer_publishes_once_on_the_mr(
    tmp_path: Path,
) -> None:
    """#948: pushed head + pending read offers once, on the MR not an issue."""
    client, host, ledger = _resume_world(tmp_path)
    try:
        # The adapter reads the pushed head's CI as pending.
        assert read_ci_result(host=host, head_sha=MR_HEAD, exclude=()) == (
            "pending",
            MR_HEAD,
        )
        record = _live_offer(ledger)
        assert record.head_sha == MR_HEAD
        outcome = _finish_offer(host, ledger, record)
        assert outcome.outcome == "unfinished"
        _assert_offer_on_mr(client)
        posts = [
            call
            for call in client.calls
            if call.startswith("POST ") and "/notes" in call
        ]
        assert len(posts) == 1
    finally:
        ledger.close()


def test_gitlab_only_resume_offer_restart_settles_exactly_once(
    tmp_path: Path,
) -> None:
    """#948: restart mid-publication replays the offer with no second write."""
    client, host, ledger = _resume_world(tmp_path)
    try:
        record = _live_offer(ledger)
        original = _interrupt_after(host, "post_comment")
        with pytest.raises(RuntimeError, match="interrupted"):
            _finish_offer(host, ledger, record)
        host.post_comment = original
        client.calls.clear()
        outcome = _finish_offer(host, ledger, record)
        assert outcome.outcome == "unfinished"
        _assert_offer_on_mr(client)
        posts = [
            call
            for call in client.calls
            if call.startswith("POST ") and "/notes" in call
        ]
        assert posts == []
    finally:
        ledger.close()


def test_gitlab_only_mr_quick_actions_refused_and_worker_notes_escaped(
    tmp_path: Path,
) -> None:
    """#948 routing: model MR QA refused pre-intent; Worker notes escaped."""
    client, host, ledger = _resume_world(tmp_path)
    try:
        mr_port = host.pull_requests
        assert getattr(mr_port, "is_gitlab_tracker", False) is True
        # A model-authored MR comment carrying a Quick Action is refused
        # before any Effect Intent is recorded and no note lands.
        ledger.open_step_execution(MR_ATTEMPT, "process", 1)
        ledger.end_step_execution(
            MR_ATTEMPT,
            "process",
            1,
            result="done",
            payload={"document": "Blocked.\n/close"},
        )
        outcome = run_post_comment(
            context=PublicationContext(
                attempt_id=MR_ATTEMPT,
                workflow_id="review",
                input_number=MR_NUMBER,
                config_digest="cfg-digest-948",
                inputs=mr_port,
                code_host=host,
                with_body="process.done.document",
                ledger=ledger,
                step_id="explain",
                seq=1,
                input_type="pull-request",
            ),
            workspace=tmp_path,
        )
        assert outcome.result == "error"
        assert "Quick Action" in outcome.detail
        assert ledger.get_step_effect(MR_ATTEMPT, "explain", 1, 0) is None
        assert client.mr_notes[MR_NUMBER] == []
        # Worker-composed Claim and terminal notes are escaped at the MR
        # port, with the Attempt Marker byte-identical and findable.
        marker_text = mr_port.format_marker(terminal_marker_for(MR_ATTEMPT))
        body = render_terminal_comment(
            attempt_id=MR_ATTEMPT,
            outcome="unfinished",
            marker_text=marker_text,
            detail="/close the request",
        )
        perform_terminal_writes(
            inputs=mr_port,
            code_host=host,
            ledger=ledger,
            attempt_id=MR_ATTEMPT,
            number=MR_NUMBER,
            input_type="pull-request",
            selection_label=MR_SELECTION_LABEL,
            end_labels=(MR_RESUME_LABEL,),
            comment_body=body,
            writes=terminal_writes_for_outcome(),
        )
        terminal = [
            note
            for note in client.mr_notes[MR_NUMBER]
            if "kind=terminal" in note["body"]
        ]
        assert len(terminal) == 1
        assert "\\/close the request" in terminal[0]["body"]
        assert marker_text in terminal[0]["body"]
        assert find_gitlab_quick_action(terminal[0]["body"]) is None
        found = mr_port.find_comment_by_marker(
            MR_NUMBER, "pull-request", terminal_marker_for(MR_ATTEMPT)
        )
        assert found is not None
        claim_marker = mr_port.format_marker(claim_marker_for(MR_ATTEMPT))
        posted = mr_port.post_claim_comment(
            MR_NUMBER,
            "pull-request",
            f"/merge\n{claim_marker}\n",
            claim_marker_for(MR_ATTEMPT),
        )
        claim_note = client.mr_notes[MR_NUMBER][-1]
        assert claim_note["id"] == posted.comment_id
        assert "\\/merge" in claim_note["body"]
        assert claim_marker in claim_note["body"]
    finally:
        ledger.close()


# --- GitLab-only merge Selection lane: drafts + ci-status filter (#949) -------


MERGE_LABEL = "agent:merge"
MERGE_ATTEMPT = "merge#31/1"


def _merge_claim_config(
    *, drafts: str = "exclude", ci_status: tuple[str, ...] = ("red", "none")
) -> ClaimConfig:
    return ClaimConfig(
        workflow_id="merge",
        input_type="pull-request",
        selection_label=MERGE_LABEL,
        base_branch="main",
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
        effective_configuration={"workflow": "merge"},
        drafts=drafts,
        ci_status=ci_status,
    )


def _merge_ci(
    client: FakeGitLabClient, job_status: str | None, *, sha: str = MR_HEAD
) -> None:
    """One pipeline on the exact head; ``None`` means no pipeline at all."""
    if job_status is None:
        client.pipelines = []
        client.pipeline_jobs = {}
    else:
        client.pipelines = [
            {"id": 11, "sha": sha, "source": "push", "status": "running"}
        ]
        client.pipeline_jobs = {
            11: [
                {
                    "id": 1,
                    "name": "test",
                    "status": job_status,
                    "allow_failure": False,
                    "web_url": "https://gitlab.example.test/jobs/1",
                    "pipeline": {"id": 11},
                }
            ]
        }
    client.commit_statuses = {}


def _merge_world(
    tmp_path: Path,
    *,
    job_status: str | None = "failed",
    mr_blocks_enabled: bool = True,
) -> tuple[FakeGitLabClient, Any, RunLedger]:
    """MR 31 human-labelled ``agent:merge``, unassigned, on ``MR_HEAD``."""
    client = seeded_gitlab_client()
    client.mr_blocks_enabled = mr_blocks_enabled
    mr = client.merge_requests[MR_NUMBER]
    mr["sha"] = MR_HEAD
    mr["labels"] = [MERGE_LABEL]
    mr["assignees"] = []
    mr["draft"] = False
    mr["work_in_progress"] = False
    mr["detailed_merge_status"] = "mergeable"
    client.branches = {"main": MR_TIP}
    client.mr_notes[MR_NUMBER] = []
    client.mr_label_events[MR_NUMBER] = [
        _event(
            1, "add", HUMAN_ID, HUMAN_LOGIN, T_ADD_HUMAN, label=MERGE_LABEL
        )
    ]
    _merge_ci(client, job_status)
    host = make_gitlab_code_host(client)
    ledger = RunLedger(tmp_path / "ledger.db")
    client.calls.clear()
    return client, host, ledger


def _merge_sweep(host: Any, ledger: RunLedger, config: ClaimConfig) -> Any:
    return sweep_and_claim(
        host.pull_requests,
        host,
        ledger,
        config,
        merge_base_resolver=lambda _head, _tip: MR_TIP,
    )


def _mr_writes(client: FakeGitLabClient) -> list[str]:
    return [
        call
        for call in client.calls
        if call.startswith(("POST ", "PUT ", "DELETE "))
    ]


@pytest.mark.parametrize(
    ("job_status", "expected"),
    [("failed", "red"), (None, "none")],
)
def test_gitlab_only_merge_selection_claims_red_and_none_and_pins_ci(
    tmp_path: Path,
    job_status: str | None,
    expected: str,
) -> None:
    """#949: ``[red, none]`` claims red and no-pipeline heads, CI pinned."""
    client, host, ledger = _merge_world(tmp_path, job_status=job_status)
    try:
        claimed = _merge_sweep(host, ledger, _merge_claim_config())
        assert isinstance(claimed, ConfirmedClaim)
        assert claimed.workflow_id == "merge"
        assert claimed.input_number == MR_NUMBER
        assert claimed.pin.input_type == "pull-request"
        assert claimed.pin.selection_actor == HUMAN_LOGIN
        assert claimed.pin.ci_status_result == expected
        assert claimed.pin.ci_status_sha == MR_HEAD
        assert client.merge_requests[MR_NUMBER]["assignees"]
    finally:
        ledger.close()


def test_gitlab_only_merge_selection_claims_when_blocks_endpoint_absent(
    tmp_path: Path,
) -> None:
    """#965: a CE-shaped missing /blocks endpoint does not stop the Claim."""
    client, host, ledger = _merge_world(
        tmp_path, job_status="failed", mr_blocks_enabled=False
    )
    try:
        claimed = _merge_sweep(host, ledger, _merge_claim_config())
        assert isinstance(claimed, ConfirmedClaim)
        assert claimed.input_number == MR_NUMBER
        assert claimed.pin.input_type == "pull-request"
        assert client.merge_requests[MR_NUMBER]["assignees"]
    finally:
        ledger.close()


def test_gitlab_only_merge_lane_without_blocks_endpoint_reaches_terminal_state(
    tmp_path: Path,
) -> None:
    """#965: without /blocks, Claim proceeds through terminal finalisation."""
    client, host, ledger = _merge_world(
        tmp_path, job_status="failed", mr_blocks_enabled=False
    )
    try:
        claimed = _merge_sweep(host, ledger, _merge_claim_config())
        assert isinstance(claimed, ConfirmedClaim)
        assert client.merge_requests[MR_NUMBER]["assignees"]
        if not ledger.has_attempt(claimed.attempt_id):
            ledger.open_attempt(
                claimed.attempt_id, effective_configuration={"workflow": "merge"}
            )
        body = render_terminal_comment(
            attempt_id=claimed.attempt_id,
            outcome="completed",
            marker_text=host.pull_requests.format_marker(
                terminal_marker_for(claimed.attempt_id)
            ),
            detail="Merged via the merge lane.",
        )
        perform_terminal_writes(
            inputs=host.pull_requests,
            code_host=host,
            ledger=ledger,
            attempt_id=claimed.attempt_id,
            number=MR_NUMBER,
            input_type="pull-request",
            selection_label=MERGE_LABEL,
            end_labels=("agent:done",),
            comment_body=body,
            writes=terminal_writes_for_outcome(),
        )
        terminal_notes = [
            note
            for note in client.mr_notes[MR_NUMBER]
            if "kind=terminal" in note["body"]
        ]
        assert len(terminal_notes) == 1
        assert claimed.attempt_id in terminal_notes[0]["body"]
        labels = client.merge_requests[MR_NUMBER]["labels"]
        assert MERGE_LABEL not in labels
        assert "agent:done" in labels
        assert client.merge_requests[MR_NUMBER]["assignees"] == []
        assert client.merge_requests[MR_NUMBER]["state"] == "opened"
        assert ledger.get_attempt_pin(claimed.attempt_id) is not None
    finally:
        ledger.close()


@pytest.mark.parametrize("job_status", ["success", "running"])
def test_gitlab_only_merge_selection_leaves_green_and_pending_untouched(
    tmp_path: Path, job_status: str
) -> None:
    """#949: green/pending heads keep their label and are never claimed."""
    client, host, ledger = _merge_world(tmp_path, job_status=job_status)
    try:
        claimed = _merge_sweep(host, ledger, _merge_claim_config())
        assert claimed is None
        assert _mr_writes(client) == []
        assert client.merge_requests[MR_NUMBER]["labels"] == [MERGE_LABEL]
        assert client.merge_requests[MR_NUMBER]["assignees"] == []
        assert client.mr_notes[MR_NUMBER] == []
        assert ledger.get_attempt_pin(MERGE_ATTEMPT) is None
    finally:
        ledger.close()


@pytest.mark.parametrize("draft_field", ["draft", "work_in_progress"])
@pytest.mark.parametrize(
    ("drafts", "expected_claim"), [("exclude", False), ("include", True)]
)
def test_gitlab_only_merge_selection_draft_eligibility(
    tmp_path: Path, draft_field: str, drafts: str, expected_claim: bool
) -> None:
    """#949: a draft MR is ineligible under exclude, eligible under include."""
    client, host, ledger = _merge_world(tmp_path, job_status="failed")
    try:
        client.merge_requests[MR_NUMBER][draft_field] = True
        claimed = _merge_sweep(
            host, ledger, _merge_claim_config(drafts=drafts)
        )
        if expected_claim:
            assert isinstance(claimed, ConfirmedClaim)
            assert claimed.pin.ci_status_result == "red"
        else:
            assert claimed is None
            assert _mr_writes(client) == []
            assert client.merge_requests[MR_NUMBER]["labels"] == [MERGE_LABEL]
            assert ledger.get_attempt_pin(MERGE_ATTEMPT) is None
    finally:
        ledger.close()


def _merge_attempt_after_assign_change(
    tmp_path: Path, change: Any
) -> tuple[Any, FakeGitLabClient, RunLedger]:
    """Start a Claim on the red head; ``change`` runs right after assign."""
    client, host, ledger = _merge_world(tmp_path, job_status="failed")
    candidates = host.pull_requests.list_pull_request_candidates(MERGE_LABEL)
    assert len(candidates) == 1
    original_assign = host.assign_input

    def assigning(*args: Any, **kwargs: Any) -> Any:
        result = original_assign(*args, **kwargs)
        change(client)
        return result

    host.assign_input = assigning
    claimed = attempt_claim(
        host.pull_requests,
        host,
        ledger,
        _merge_claim_config(),
        candidates[0],
        identity_mode="dedicated",
        merge_base_resolver=lambda _head, _tip: MR_TIP,
    )
    return claimed, client, ledger


def test_gitlab_only_merge_readback_ci_change_releases_claim(
    tmp_path: Path,
) -> None:
    """#949: CI turning green by read-back releases with ``ci-status``."""
    def turn_green(client: FakeGitLabClient) -> None:
        client.pipeline_jobs[11][0]["status"] = "success"

    claimed, client, ledger = _merge_attempt_after_assign_change(
        tmp_path, turn_green
    )
    try:
        assert isinstance(claimed, ReleasedClaim)
        assert claimed.reason == "ci-status"
        assert ledger.get_attempt_pin(MERGE_ATTEMPT) is None
        assignees = client.merge_requests[MR_NUMBER]["assignees"]
        assert all(a.get("username") != AGENT_LOGIN for a in assignees)
    finally:
        ledger.close()


@pytest.mark.parametrize("mode", ["denied", "malformed"])
def test_gitlab_only_merge_readback_ci_failure_releases_claim(
    tmp_path: Path, mode: str
) -> None:
    """#949: a failed CI read at read-back releases ``ci-status-unavailable``."""
    def break_reads(client: FakeGitLabClient) -> None:
        if mode == "denied":
            client.forced[("GET", "/projects/77/pipelines")] = (403, {})
        else:
            client.malformed_prefixes.add("/projects/77/pipelines")

    claimed, _client, ledger = _merge_attempt_after_assign_change(
        tmp_path, break_reads
    )
    try:
        assert isinstance(claimed, ReleasedClaim)
        assert claimed.reason == "ci-status-unavailable"
        assert ledger.get_attempt_pin(MERGE_ATTEMPT) is None
    finally:
        ledger.close()


# --- GitLab-only issue -> merge Relay (#997) -----------------------------------

RELAY_MERGE_LABEL = "relay:merge"
RELAY_SENDER_ATTEMPT = "implement#31/1"


def _relay_sender_workflow() -> Workflow:
    return Workflow(
        id="implement",
        model="sonnet",
        input=InputDecl(type="issue", label="ready-for-agent"),
        ceiling=AttemptCeiling(
            cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5
        ),
        outcomes={"completed": ("agent-pr-open",)},
        relays={"completed": "merge"},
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


def _relay_merge_workflow() -> Workflow:
    return Workflow(
        id="merge",
        model="sonnet",
        input=InputDecl(
            type="pull-request",
            label=MERGE_LABEL,
            relay_label=RELAY_MERGE_LABEL,
            ci_status=("red", "none"),
        ),
        ceiling=AttemptCeiling(
            cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5
        ),
        start="work",
        defaults_routes={
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
        },
        steps={
            "work": WorkflowStep(
                id="work",
                operation="read-ci-status",
                max_executions=1,
                routes={
                    "red": RouteTarget(end="completed"),
                    "green": RouteTarget(end="completed"),
                    "pending": RouteTarget(end="unfinished"),
                    "none": RouteTarget(end="completed"),
                },
            ),
        },
    )


def _relay_finish_sender(ledger: RunLedger, tracker: Any, host: Any) -> None:
    finish_attempt(
        inputs=tracker,
        code_host=host,
        ledger=ledger,
        attempt_id=RELAY_SENDER_ATTEMPT,
        target=FinalisationTarget(
            number=MR_NUMBER, input_type="issue", selection_label="ready-for-agent"
        ),
        decision=WorkflowEnded(
            category="completed",
            reason="ended at end completed after result done of step work",
            ending_step="work",
            step_result="done",
            workflow_end="completed",
        ),
        end_labels_for={},
    )


@pytest.mark.parametrize(
    ("job_status", "expected_claim"),
    [("failed", True), (None, True), ("success", False), ("running", False)],
)
def test_gitlab_only_issue_to_merge_relay_same_number(
    tmp_path: Path, job_status: str | None, expected_claim: bool
) -> None:
    """#997: implement#31 hands MR !31 (not issue #31) to merge, CI-gated."""
    from coding_agent.inputs.queue import list_eligible_inputs
    from coding_agent.inputs.relay import RelayConfig
    from coding_agent.runtime.relay import parse_relay_block

    client, host, ledger = _merge_world(tmp_path, job_status=job_status)
    try:
        # Issue #31 and merge request !31 share a number on GitLab; they
        # are different objects with separate note collections.
        issue31 = dict(client.issues[30])
        issue31.update(
            {
                "iid": MR_NUMBER,
                "id": 3031,
                "labels": ["ready-for-agent"],
                "assignees": [{"id": AGENT_ID, "username": AGENT_LOGIN}],
            }
        )
        client.issues[MR_NUMBER] = issue31
        client.notes[MR_NUMBER] = []
        client.merge_requests[MR_NUMBER]["labels"] = ["keep-me"]
        client.mr_notes[MR_NUMBER] = []
        sender, receiver = _relay_sender_workflow(), _relay_merge_workflow()
        tracker = make_gitlab_tracker(client)
        ledger.open_attempt(
            RELAY_SENDER_ATTEMPT,
            effective_configuration=full_effective_configuration(
                sender, other_workflows=(receiver,)
            ),
        )
        ledger.record_attempt_pin(
            AttemptPin(
                attempt_id=RELAY_SENDER_ATTEMPT,
                workflow_id="implement",
                input_type="issue",
                input_number=MR_NUMBER,
                title="t",
                body="b",
                fingerprint="f",
                base_revision="a" * 40,
                selection_actor="alice",
                selection_actor_id=42,
                selection_actor_type="User",
                selection_actor_at="2026-11-01T00:00:00Z",
                identity_mode="dedicated",
            )
        )
        ledger.record_step_effect_intent(
            RELAY_SENDER_ATTEMPT,
            "open-pr",
            1,
            0,
            rendered_payload="open-pull-request implement#31/1",
            expected_target={"operation": "open-pull-request"},
        )
        ledger.record_step_effect_receipt(
            RELAY_SENDER_ATTEMPT, "open-pr", 1, 0, remote_id=str(MR_NUMBER)
        )

        _relay_finish_sender(ledger, tracker, host)
        _relay_finish_sender(ledger, tracker, host)  # recovery replay

        mr = client.merge_requests[MR_NUMBER]
        assert mr["labels"] == ["keep-me", RELAY_MERGE_LABEL]
        issue_labels = client.issues[MR_NUMBER]["labels"]
        assert RELAY_MERGE_LABEL not in issue_labels
        assert "ready-for-agent" not in issue_labels
        assert len(client.mr_notes[MR_NUMBER]) == 1
        assert len(client.notes[MR_NUMBER]) == 1
        record = parse_relay_block(client.mr_notes[MR_NUMBER][0]["body"])
        assert record is not None
        assert (record.issue, record.pull_request, record.version) == (
            MR_NUMBER,
            MR_NUMBER,
            1,
        )
        assert record.origin.actor == "alice"
        assert (
            host.pull_requests.format_marker(
                terminal_marker_for(RELAY_SENDER_ATTEMPT)
            )
            in client.mr_notes[MR_NUMBER][0]["body"]
        )

        relay_config = RelayConfig(
            workflow_id="merge",
            relay_label=RELAY_MERGE_LABEL,
            agent_login=AGENT_LOGIN,
            agent_id=AGENT_ID,
            base_branch="main",
            effective_configuration={
                "workflow": {
                    "id": "merge",
                    "input": {"relay_label": RELAY_MERGE_LABEL},
                    "relay_sources": {"implement": ["completed"]},
                }
            },
        )
        enumeration = list_eligible_inputs(
            host.pull_requests,
            host,
            ledger,
            _merge_claim_config(),
            relay=relay_config,
        )
        lanes = [(e.number, e.lane) for e in enumeration.entries]
        if expected_claim:
            assert (MR_NUMBER, "relay") in lanes
        else:
            assert all(number != MR_NUMBER for number, _lane in lanes)

        client.calls.clear()
        claimed = sweep_and_claim(
            host.pull_requests,
            host,
            ledger,
            _merge_claim_config(),
            relay=relay_config,
            merge_base_resolver=lambda _head, _tip: MR_TIP,
        )
        if expected_claim:
            assert isinstance(claimed, ConfirmedClaim)
            assert claimed.input_number == MR_NUMBER
            assert claimed.pin.input_type == "pull-request"
            # The originating human authorisation rides the record.
            assert claimed.pin.selection_actor == "alice"
            assert claimed.pin.selection_actor_id == 42
            assert claimed.pin.relay_source_issue == MR_NUMBER
        else:
            assert claimed is None
            assert _mr_writes(client) == []
            assert mr["labels"] == ["keep-me", RELAY_MERGE_LABEL]
            assert mr["assignees"] == []
            assert len(client.mr_notes[MR_NUMBER]) == 1
            assert ledger.get_attempt_pin(MERGE_ATTEMPT) is None
    finally:
        ledger.close()


# --- The ops-guide merge example, run end to end (#969) -----------------------
#
# The YAML is taken verbatim from the guide (``_ops_guide_merge_example`` in
# ``test_gitlab_only``) and driven through ``run_workflow`` with the production
# executor: a real agent step (scripted model, real workspace-write tools), a
# real ``LocalOperationRunner`` over a local bare remote, and CI / conflict
# reads through the GitLab fake. The only test-local double is
# ``_PushedHeadCiHost``: GitLab starts a pipeline on a push, so a pushed head
# with no recorded pipeline reads ``pending`` until the test settles it.

GUIDE_RESUME_LABEL = "ci:resume"


@dataclass
class _GuideWorld:
    repo: Path
    bare: Path
    base_tip: str
    old_head: str
    client: FakeGitLabClient
    host: Any
    ledger: RunLedger
    workflow: Workflow


class _PushedHeadCiHost:
    """Delegate to the GitLab host; an unrecorded head reads as running CI."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def list_ci_actions_jobs(self, head_sha: str) -> list[CiActionsJob]:
        jobs: list[CiActionsJob] = self._inner.list_ci_actions_jobs(head_sha)
        if jobs:
            return jobs
        return [
            CiActionsJob(
                job_id=99,
                run_id=99,
                workflow_name="ci",
                job_name="test",
                status="in_progress",
                conclusion=None,
                head_sha=head_sha,
                details_url="https://gitlab.example.test/jobs/99",
            )
        ]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _guide_workflow(tmp_path: Path) -> Workflow:
    """The exact v5 merge example printed in the ops guide, loaded."""
    path = tmp_path / "guide-workflows.yaml"
    path.write_text(_ops_guide_merge_example(), encoding="utf-8")
    cfg, faults = load_config(path)
    assert faults == [], [(fault.path, fault.detail) for fault in faults]
    assert cfg is not None
    return cfg.workflows["merge"]


def _guide_ci(client: FakeGitLabClient, sha: str, job_status: str) -> None:
    """One pipeline on ``sha`` whose single job reads ``job_status``."""
    _merge_ci(client, job_status, sha=sha)


def _guide_world(
    tmp_path: Path,
    *,
    job_status: str = "failed",
    merge_status: str = "mergeable",
    conflicted_base: bool = False,
) -> _GuideWorld:
    """A real git repo (``feature`` at the old MR head) plus the fake MR 31."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-qb", "main", cwd=repo)
    _git("config", "user.email", "agent@example.com", cwd=repo)
    _git("config", "user.name", "agent", cwd=repo)
    (repo / "file.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
    (repo / "other.txt").write_text("other\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "base", cwd=repo)
    base_tip = _git("rev-parse", "HEAD", cwd=repo)
    _git("checkout", "-qb", "feature", cwd=repo)
    (repo / "file.txt").write_text("line1\nfeature\nline3\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "feature work", cwd=repo)
    old_head = _git("rev-parse", "HEAD", cwd=repo)
    if conflicted_base:
        _git("checkout", "-q", "main", cwd=repo)
        (repo / "file.txt").write_text("line1\nbase\nline3\n", encoding="utf-8")
        _git("add", "-A", cwd=repo)
        _git("commit", "-qm", "base moves", cwd=repo)
        base_tip = _git("rev-parse", "HEAD", cwd=repo)
        _git("checkout", "-q", "feature", cwd=repo)
    bare = _init_bare(tmp_path / "remote.git")
    _git("push", "-q", str(bare), "main", "feature", cwd=repo)

    client = seeded_gitlab_client()
    mr = client.merge_requests[MR_NUMBER]
    mr["sha"] = old_head
    mr["labels"] = [MERGE_LABEL]
    mr["assignees"] = []
    mr["draft"] = False
    mr["work_in_progress"] = False
    mr["detailed_merge_status"] = merge_status
    client.branches = {"main": base_tip, "feature": old_head}
    client.mr_notes[MR_NUMBER] = []
    client.mr_label_events[MR_NUMBER] = [
        _event(1, "add", HUMAN_ID, HUMAN_LOGIN, T_ADD_HUMAN, label=MERGE_LABEL)
    ]
    _guide_ci(client, old_head, job_status)
    client.calls.clear()
    return _GuideWorld(
        repo=repo,
        bare=bare,
        base_tip=base_tip,
        old_head=old_head,
        client=client,
        host=make_gitlab_code_host(client),
        ledger=RunLedger(tmp_path / "ledger.db"),
        workflow=_guide_workflow(tmp_path),
    )


def _guide_model(edit: tuple[str, str] | None) -> ScriptedModel:
    """A model that optionally writes one file, then reports ``fixed``."""
    messages: list[AIMessage] = []
    if edit is not None:
        messages.append(
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"path": edit[0], "content": edit[1]},
                        "id": "w1",
                        "type": "tool_call",
                    }
                ],
            )
        )
    messages.append(
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": REPORT_TOOL_NAME,
                    "args": {
                        "result": "fixed",
                        "payload_json": json.dumps({"summary": "fixed"}),
                    },
                    "id": "r1",
                    "type": "tool_call",
                }
            ],
        )
    )
    return ScriptedModel(messages)


def _run_guide_attempt(
    world: _GuideWorld,
    tmp_path: Path,
    *,
    attempt_id: str,
    head: str,
    model: ScriptedModel,
    start_step: str | None = None,
) -> WorkflowResult:
    """Run one Attempt of the guide Workflow through the production executor."""
    evidence_dir = tmp_path / "evidence" / attempt_id.replace("#", "_").replace("/", "_")
    evidence_dir.mkdir(parents=True, exist_ok=True)
    deps = make_agent_step_deps(
        model=model,
        workspace=world.repo,
        tmp_path=tmp_path,
        attempt=make_attempt(
            attempt_id=attempt_id,
            workflow_id="merge",
            input_type="pull-request",
            input_number=MR_NUMBER,
            title="a pull title",
            body="a pull body",
            base_revision=world.base_tip,
            current_revision=head,
        ),
        ledger=world.ledger,
        budgets=make_budgets(world.workflow, attempt_id=attempt_id),
        attempt_branch="feature",
        evidence_dir=evidence_dir,
    )
    operations = LocalOperationRunner(
        git=_workspace_git(world.repo, world.bare),
        start_commit=head,
        matrix=load_toolchain_matrix(
            {
                "schema": 2,
                "toolchains": {
                    "python": {
                        "version": "3.13.9",
                        "package_managers": {"uv": {"version": "0.6.1"}},
                    },
                },
            }
        ),
        service_env={},
        prober=SocketServiceProber(),
        runner=FakeCommandRunner(),
        evidence_dir=evidence_dir,
        attempt_branch="feature",
        input_type="pull-request",
        head_branch="feature",
        expected_head=head,
        base_tip=world.base_tip,
        input_number=MR_NUMBER,
        code_host=_PushedHeadCiHost(world.host),
    )
    return run_workflow(
        workflow=world.workflow,
        attempt_id=attempt_id,
        ledger=world.ledger,
        step_executor=ProductionStepExecutor(
            agent_deps=deps, operation_runner=operations
        ),
        start_step=start_step,
    )


def _guide_executions(ledger: RunLedger, attempt_id: str) -> list[tuple[str, str | None]]:
    return [
        (record.step_id, record.result)
        for record in ledger.list_step_executions(attempt_id)
    ]


def _guide_remote_head(world: _GuideWorld) -> str:
    return _git("rev-parse", "refs/heads/feature", cwd=world.bare)


def _guide_model_text(model: ScriptedModel) -> str:
    return " ".join(
        str(message.content)
        for invocation in model.invocations
        for message in invocation
    )


def _guide_finish_offer(
    world: _GuideWorld, attempt_id: str, result: WorkflowResult
) -> CiResumeRecord:
    """Decide and publish the Resume Offer for an unfinished Attempt, for real."""
    record = _decide_live_ci_resume(
        ledger=world.ledger,
        workflow=world.workflow,
        result=result,
        number=MR_NUMBER,
        attempt_branch="feature",
    )
    assert isinstance(record, CiResumeRecord), record
    outcome = finish_attempt(
        inputs=world.host.pull_requests,
        code_host=world.host,
        ledger=world.ledger,
        attempt_id=attempt_id,
        target=FinalisationTarget(
            number=MR_NUMBER,
            input_type="pull-request",
            selection_label=MERGE_LABEL,
        ),
        decision=WorkflowEnded(
            category="unfinished",
            reason=result.reason or "ci pending",
            ending_step=result.ending_step,
            step_result=result.step_result,
            workflow_end="unfinished",
        ),
        end_labels_for={"unfinished": ("ready-for-human",)},
        resume=record,
    )
    assert outcome.outcome == "unfinished"
    return record


def _guide_resume_entry(world: _GuideWorld) -> str:
    """The guide Workflow's own ``ci-resume.entry`` (asserted ``conflict``)."""
    assert world.workflow.ci_resume is not None
    return world.workflow.ci_resume.entry


def _guide_resume_claim(world: _GuideWorld) -> ConfirmedClaim:
    """A real resume sweep claim on the offer the previous Attempt published."""
    ci_resume = world.workflow.ci_resume
    assert ci_resume is not None
    effective = {
        "workflow": {
            "id": "merge",
            "input": {"label": MERGE_LABEL},
            "ci_resume": {
                "label": ci_resume.label,
                "max_resumes": ci_resume.max_resumes,
                "entry": ci_resume.entry,
            },
        }
    }
    claim_config = ClaimConfig(
        workflow_id="merge",
        input_type="pull-request",
        selection_label=MERGE_LABEL,
        base_branch="main",
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
        effective_configuration=effective,
        drafts="exclude",
        ci_status=("red", "none"),
    )
    resume_config = ResumeConfig(
        workflow_id="merge",
        resume_label=ci_resume.label,
        entry=ci_resume.entry,
        limit=ci_resume.max_resumes,
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
        base_branch="main",
        effective_configuration=effective,
    )
    diagnostics: list[tuple[int, str]] = []
    claimed = sweep_and_claim(
        world.host.pull_requests,
        world.host,
        world.ledger,
        claim_config,
        merge_base_resolver=lambda _head, _tip: world.base_tip,
        resume=resume_config,
        resume_diagnose=lambda number, reason: diagnostics.append((number, reason)),
    )
    assert isinstance(claimed, ConfirmedClaim), (claimed, diagnostics)
    return claimed


def _guide_reflect_push(world: _GuideWorld, new_head: str) -> None:
    """GitLab shows the pushed source-branch head on the MR."""
    world.client.merge_requests[MR_NUMBER]["sha"] = new_head
    world.client.branches["feature"] = new_head


def test_ops_guide_merge_example_repairs_red_ci_and_resumes_to_green(
    tmp_path: Path,
) -> None:
    """#969: the guide example fixes failed CI, pushes, resumes, ends completed.

    Failed CI on the MR head reaches the agent as ``ci.facts`` (with the
    failed job's log tail); the scripted model edits a file and the push
    fast-forwards the source branch. ``confirm`` reads the pushed head as
    ``pending``, so the Attempt ends ``unfinished`` with a Resume Offer on
    exactly that head. A red CI result on the resumed Attempt routes back to
    ``resolve`` (never ``completed``), pushes again, and a green result on
    the next resume completes. The MR stays open throughout.
    """
    world = _guide_world(tmp_path, job_status="failed")
    try:
        claimed = sweep_and_claim(
            world.host.pull_requests,
            world.host,
            world.ledger,
            _merge_claim_config(),
            merge_base_resolver=lambda _head, _tip: world.base_tip,
        )
        assert isinstance(claimed, ConfirmedClaim)
        assert claimed.pin.input_head == world.old_head

        # First pass: red -> resolve -> push -> confirm(pending).
        model = _guide_model(("fix.txt", "fixed once\n"))
        result = _run_guide_attempt(
            world,
            tmp_path,
            attempt_id=claimed.attempt_id,
            head=world.old_head,
            model=model,
        )
        assert result.outcome == "unfinished", result
        assert result.ending_step == "confirm"
        assert result.step_result == "pending"
        executions = _guide_executions(world.ledger, claimed.attempt_id)
        assert executions[0] == ("conflict", "clear")
        assert ("ci", "red") in executions
        assert ("resolve", "fixed") in executions
        assert ("push", "pushed") in executions
        assert "write_file" in model.bound_tool_names
        offered_text = _guide_model_text(model)
        assert "log_tail" in offered_text
        assert "trace" in offered_text

        head2 = _guide_remote_head(world)
        assert head2 != world.old_head
        assert _git("rev-parse", "HEAD", cwd=world.repo) == head2
        assert _git("show", "feature:fix.txt", cwd=world.bare) == "fixed once"
        _guide_reflect_push(world, head2)

        record = _guide_finish_offer(world, claimed.attempt_id, result)
        assert record.head_sha == head2
        assert record.used == 0
        labels = world.client.merge_requests[MR_NUMBER]["labels"]
        assert GUIDE_RESUME_LABEL in labels
        assert MERGE_LABEL not in labels

        # Resume 1: CI on head2 is red again -> resolve, push, confirm(pending).
        _guide_ci(world.client, head2, "failed")
        resumed = _guide_resume_claim(world)
        assert resumed.attempt_id == "merge#31/2"
        assert resumed.pin.input_head == head2
        model2 = _guide_model(("fix.txt", "fixed twice\n"))
        result2 = _run_guide_attempt(
            world,
            tmp_path,
            attempt_id=resumed.attempt_id,
            head=head2,
            model=model2,
            start_step=_guide_resume_entry(world),
        )
        assert result2.outcome == "unfinished", result2
        assert result2.ending_step == "confirm"
        assert result2.step_result == "pending"
        executions2 = _guide_executions(world.ledger, resumed.attempt_id)
        assert executions2[0] == ("conflict", "clear")
        assert ("ci", "red") in executions2
        assert ("resolve", "fixed") in executions2
        assert ("push", "pushed") in executions2
        head3 = _guide_remote_head(world)
        assert head3 != head2
        assert _git("show", "feature:fix.txt", cwd=world.bare) == "fixed twice"
        _guide_reflect_push(world, head3)

        record2 = _guide_finish_offer(world, resumed.attempt_id, result2)
        assert record2.head_sha == head3
        assert record2.used == 1

        # Resume 2: CI on head3 is green -> conflict(clear) -> ci(green).
        _guide_ci(world.client, head3, "success")
        resumed2 = _guide_resume_claim(world)
        assert resumed2.attempt_id == "merge#31/3"
        idle_model = ScriptedModel([])
        result3 = _run_guide_attempt(
            world,
            tmp_path,
            attempt_id=resumed2.attempt_id,
            head=head3,
            model=idle_model,
            start_step=_guide_resume_entry(world),
        )
        assert result3.outcome == "completed", result3
        assert result3.ending_step == "ci"
        assert result3.step_result == "green"
        assert idle_model.invocations == []

        # The merge request was never merged or closed.
        mr = world.client.merge_requests[MR_NUMBER]
        assert mr["state"] == "opened"
        assert not any(
            "/merge_requests/31/merge" in call for call in world.client.calls
        )
        assert not any(call.startswith("DELETE ") for call in world.client.calls)
    finally:
        world.ledger.close()


def test_ops_guide_merge_no_changes_on_a_red_head_fails_at_confirm(
    tmp_path: Path,
) -> None:
    """#969: ``no-changes`` + ``confirm.red`` ends ``failed``, never completed."""
    world = _guide_world(tmp_path, job_status="failed")
    try:
        model = _guide_model(None)
        result = _run_guide_attempt(
            world,
            tmp_path,
            attempt_id="merge#31/1",
            head=world.old_head,
            model=model,
        )
        assert result.outcome == "failed", result
        assert result.ending_step == "confirm"
        assert result.step_result == "red"
        executions = _guide_executions(world.ledger, "merge#31/1")
        assert ("push", "no-changes") in executions
        assert ("confirm", "red") in executions
        assert _guide_remote_head(world) == world.old_head
    finally:
        world.ledger.close()


def test_ops_guide_merge_unknown_conflict_routes_to_ci(tmp_path: Path) -> None:
    """#969: ``conflict.unknown`` goes to ``ci``; a green there completes."""
    world = _guide_world(
        tmp_path, job_status="success", merge_status="checking"
    )
    try:
        result = _run_guide_attempt(
            world,
            tmp_path,
            attempt_id="merge#31/1",
            head=world.old_head,
            model=ScriptedModel([]),
        )
        assert result.outcome == "completed", result
        assert _guide_executions(world.ledger, "merge#31/1") == [
            ("conflict", "unknown"),
            ("ci", "green"),
        ]
    finally:
        world.ledger.close()


def test_ops_guide_merge_pending_without_a_push_makes_no_offer(
    tmp_path: Path,
) -> None:
    """#969: a pending read on a head the series never published offers nothing."""
    world = _guide_world(tmp_path, job_status="running")
    try:
        result = _run_guide_attempt(
            world,
            tmp_path,
            attempt_id="merge#31/1",
            head=world.old_head,
            model=ScriptedModel([]),
        )
        assert result.outcome == "unfinished", result
        assert result.ending_step == "ci"
        assert result.step_result == "pending"
        record = _decide_live_ci_resume(
            ledger=world.ledger,
            workflow=world.workflow,
            result=result,
            number=MR_NUMBER,
            attempt_branch="feature",
        )
        assert not isinstance(record, CiResumeRecord)
    finally:
        world.ledger.close()


def test_ops_guide_merge_base_conflict_is_repaired_as_a_merge_commit(
    tmp_path: Path,
) -> None:
    """#969: a resumed Base Conflict is repaired as a two-parent merge commit.

    After a first Attempt publishes a fix and a Resume Offer, the base moves
    onto the same lines: the resume claim (entry ``conflict``) routes
    ``conflicting -> sync -> resolve -> push``. The pushed commit's parents
    are the Input Head and the pinned Base Tip, the agent edited only the
    conflicted path, and every other path keeps its Input Head content.
    """
    world = _guide_world(tmp_path, job_status="failed")
    try:
        claimed = sweep_and_claim(
            world.host.pull_requests,
            world.host,
            world.ledger,
            _merge_claim_config(),
            merge_base_resolver=lambda _head, _tip: world.base_tip,
        )
        assert isinstance(claimed, ConfirmedClaim)
        result = _run_guide_attempt(
            world,
            tmp_path,
            attempt_id=claimed.attempt_id,
            head=world.old_head,
            model=_guide_model(("fix.txt", "fixed\n")),
        )
        assert result.outcome == "unfinished", result
        head2 = _guide_remote_head(world)
        _guide_reflect_push(world, head2)
        record = _guide_finish_offer(world, claimed.attempt_id, result)
        assert record.head_sha == head2

        # The base branch moves onto the feature's lines after the offer.
        _git("checkout", "-q", "main", cwd=world.repo)
        (world.repo / "file.txt").write_text(
            "line1\nbase\nline3\n", encoding="utf-8"
        )
        _git("add", "-A", cwd=world.repo)
        _git("commit", "-qm", "base moves", cwd=world.repo)
        new_tip = _git("rev-parse", "HEAD", cwd=world.repo)
        _git("checkout", "-q", "feature", cwd=world.repo)
        _git("push", "-q", str(world.bare), "main", cwd=world.repo)
        world.base_tip = new_tip
        world.client.branches["main"] = new_tip
        world.client.merge_requests[MR_NUMBER]["detailed_merge_status"] = (
            "conflict"
        )
        world.client.merge_requests[MR_NUMBER]["has_conflicts"] = True
        _guide_ci(world.client, head2, "running")

        resumed = _guide_resume_claim(world)
        assert resumed.attempt_id == "merge#31/2"
        assert resumed.pin.input_head == head2
        assert resumed.pin.resume_reason == "base-conflict"
        model = _guide_model(("file.txt", "line1\nresolved\nline3\n"))
        result2 = _run_guide_attempt(
            world,
            tmp_path,
            attempt_id=resumed.attempt_id,
            head=head2,
            model=model,
            start_step=_guide_resume_entry(world),
        )
        # confirm reads the pushed head as pending (no pipeline recorded).
        assert result2.outcome == "unfinished", result2
        executions = _guide_executions(world.ledger, resumed.attempt_id)
        assert executions[0] == ("conflict", "conflicting")
        assert ("sync", "conflicted") in executions
        assert ("resolve", "fixed") in executions
        assert ("push", "pushed") in executions
        model_text = _guide_model_text(model)
        assert "conflicted_paths" in model_text
        assert "file.txt" in model_text

        pushed = _guide_remote_head(world)
        parents = _git("rev-list", "--parents", "-n", "1", pushed, cwd=world.bare)
        assert parents.split()[1:] == [head2, new_tip]
        assert (
            _git("show", "feature:file.txt", cwd=world.bare)
            == "line1\nresolved\nline3"
        )
        # Non-conflicted paths are exactly as on the Input Head.
        for path in ("other.txt", "fix.txt"):
            assert _git("show", f"feature:{path}", cwd=world.bare) == _git(
                "show", f"{head2}:{path}", cwd=world.repo
            )
    finally:
        world.ledger.close()
