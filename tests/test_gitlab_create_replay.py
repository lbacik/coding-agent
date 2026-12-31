"""Replay a pending GitLab create only when safe and report collisions (issue #834)."""

from __future__ import annotations

import subprocess
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from coding_agent.inputs.gates import GateResult
from coding_agent.inputs.marker import AttemptMarker, format_attempt_marker
from coding_agent.inputs.port import InputPullRequest
from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.step_publication import (
    ClaimedRevision,
    PublicationContext,
    PullRequestBranches,
    run_open_pull_request,
)
from coding_agent.runtime.step_recovery import recover_attempt, settle_step_effect
from coding_agent.runtime.workspace_git import AttemptWorkspaceGit, BareRepoRemote

if TYPE_CHECKING:
    from coding_agent.inputs.gitlab_host import GitLabCodeHost

ATTEMPT = "implement#42/1"
WORKFLOW_ID = "implement"
CONFIG_DIGEST = "cfg-digest-834"
SITE_URL = "https://example.atlassian.net"
GITLAB_PROJECT_ID = 77
GITLAB_PROJECT_PATH = "group/project"
INSTANCE_URL = "https://gitlab.example.test"
AGENT_GITLAB_ID = 1001
BASE_BRANCH = "main"


def _ok_gate() -> Any:
    def gate() -> GateResult:
        return GateResult(status="ok", reason="")

    return gate


def _withdrawn_gate() -> Any:
    def gate() -> GateResult:
        return GateResult(status="withdrawn", reason="input withdrawn")

    return gate


class _FakeResponse:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self) -> Any:
        return self._payload


@dataclass
class _FakeGitLabClient:
    project_id: int = GITLAB_PROJECT_ID
    mrs: list[dict[str, Any]] = field(default_factory=list)
    branches: dict[str, str] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    posts: int = 0
    fail_pages: set[int] = field(default_factory=set)
    post_status: int = 201

    def _parse(self, path: str) -> tuple[str, dict[str, str]]:
        if "?" in path:
            base, qs = path.split("?", 1)
            return base, dict(urllib.parse.parse_qsl(qs))
        return path, {}

    def get(self, path: str, **kwargs: Any) -> _FakeResponse:
        _ = kwargs
        self.calls.append(f"GET {path}")
        _, query = self._parse(path)
        if path.startswith(f"/projects/{self.project_id}/repository/branches/"):
            tail = path.split("/repository/branches/")[1].split("?")[0]
            branch = urllib.parse.unquote(tail)
            if branch not in self.branches:
                return _FakeResponse(404, {"message": "404 Branch Not Found"})
            return _FakeResponse(200, {"name": branch, "commit": {"id": self.branches[branch]}})
        if path.startswith(f"/projects/{self.project_id}/merge_requests/") and "?" not in path.split("/merge_requests/")[1][:1]:
            tail = path.split("/merge_requests/")[1]
            iid_str = tail.split("?")[0].split("/")[0]
            try:
                iid = int(iid_str)
            except ValueError:
                return _FakeResponse(404, {})
            for mr in self.mrs:
                if mr.get("iid") == iid:
                    return _FakeResponse(200, dict(mr))
            return _FakeResponse(404, {})
        if path.startswith(f"/projects/{self.project_id}/merge_requests"):
            page = int(query.get("page", "1"))
            if page in self.fail_pages:
                return _FakeResponse(500, {"message": "boom"})
            assert query.get("scope") == "all", f"scope=all missing: {path}"
            assert query.get("state") == "all", f"state=all missing: {path}"
            assert "source_branch" in query, f"source_branch missing: {path}"
            branch = query["source_branch"]
            matching = [mr for mr in self.mrs if mr.get("source_branch") == branch]
            per_page = int(query.get("per_page", "100"))
            start = (page - 1) * per_page
            batch = matching[start : start + per_page]
            return _FakeResponse(200, [dict(entry) for entry in batch])
        return _FakeResponse(404, {})

    def request(self, method: str, path: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append(f"{method} {path}")
        assert method == "POST", method
        body = kwargs.get("json", {}) or {}
        head_branch = str(body.get("source_branch", ""))
        base_branch = str(body.get("target_branch", BASE_BRANCH))
        for mr in self.mrs:
            if (
                mr.get("source_branch") == head_branch
                and mr.get("target_branch") == base_branch
                and str(mr.get("state", "")) == "opened"
            ):
                return _FakeResponse(409, {"message": "There is already a merge request"})
        if self.post_status not in (200, 201):
            return _FakeResponse(self.post_status, {"message": "conflict"})
        self.posts += 1
        iid = max([int(m.get("iid", 0)) for m in self.mrs] + [0]) + 1
        new_mr: dict[str, Any] = {
            "iid": iid,
            "id": 1000 + iid,
            "project_id": self.project_id,
            "source_project_id": self.project_id,
            "target_project_id": self.project_id,
            "source_branch": head_branch,
            "target_branch": base_branch,
            "title": str(body.get("title", "")),
            "description": str(body.get("description", "")),
            "state": "opened",
            "author": {"id": AGENT_GITLAB_ID, "username": "agent"},
            "sha": self.branches.get(head_branch, "e" * 40),
            "created_at": "2026-10-01T00:00:00.000Z",
            "labels": [],
            "draft": False,
            "work_in_progress": False,
        }
        self.mrs.append(new_mr)
        return _FakeResponse(201, dict(new_mr))


def _prod_host(host: _FakeGitLabHost) -> GitLabCodeHost:
    from coding_agent.inputs.gitlab_host import GitLabCodeHost

    return GitLabCodeHost(
        project_path=host.project_path,
        project_id=host.project_id,
        instance_url=host.instance_url,
        client=host.client,  # type: ignore[arg-type]
        agent_login=host.agent_login,
        agent_id=host.agent_id,
        base_branch=host.base_branch,
    )


@dataclass
class _FakeGitLabHost:
    client: _FakeGitLabClient = field(default_factory=_FakeGitLabClient)
    project_path: str = GITLAB_PROJECT_PATH
    project_id: int = GITLAB_PROJECT_ID
    instance_url: str = INSTANCE_URL
    agent_login: str = "agent"
    agent_id: int | None = AGENT_GITLAB_ID
    base_branch: str = BASE_BRANCH

    @property
    def target_repo(self) -> str:
        return self.project_path

    @property
    def profile(self) -> Any:
        from coding_agent.inputs.profile import GITHUB_PROFILE

        return GITHUB_PROFILE

    def format_marker(self, marker: AttemptMarker) -> str:
        return format_attempt_marker(marker)

    @property
    def handoff_record_version(self) -> int:
        """The GitLab fake writes the v2 record (#995)."""
        return 2

    def delivery_reference(self, ref: str, *, draft: bool = False) -> str:
        _ = draft
        return ref

    def fetch_pull_request(self, number: int) -> InputPullRequest | None:
        try:
            return _prod_host(self).fetch_pull_request(number)
        except Exception:
            return None

    def find_pull_request(self, head_branch: str, marker: AttemptMarker) -> InputPullRequest | None:
        return _prod_host(self).find_pull_request(head_branch, marker)

    def find_open_collision(
        self, head_branch: str, base_branch: str, marker: AttemptMarker
    ) -> InputPullRequest | None:
        return _prod_host(self).find_open_collision(head_branch, base_branch, marker)

    def find_open_on_branch_pair(
        self, head_branch: str, base_branch: str
    ) -> InputPullRequest | None:
        return _prod_host(self).find_open_on_branch_pair(head_branch, base_branch)

    def fetch_branch_sha(self, branch: str) -> str | None:
        return _prod_host(self).fetch_branch_sha(branch)

    def fetch_base_tip(self, branch: str) -> str:
        return _prod_host(self).fetch_base_tip(branch)

    def open_pull_request(
        self,
        *,
        title: str,
        head_branch: str,
        base_branch: str,
        body: str,
        draft: bool = False,
        marker: AttemptMarker,
    ) -> InputPullRequest:
        return _prod_host(self).open_pull_request(
            title=title,
            head_branch=head_branch,
            base_branch=base_branch,
            body=body,
            draft=draft,
            marker=marker,
        )


@dataclass
class _FakeJiraTracker:
    project: str = "PROJ"
    site_url: str = SITE_URL
    transition_calls: int = 0

    def delivery_reference(self, ref: str, *, draft: bool = False) -> str:
        _ = draft
        if ref.startswith(f"{self.project}-"):
            return ref
        return f"{self.project}-{ref}"


def _marker() -> AttemptMarker:
    return AttemptMarker(
        attempt=ATTEMPT, kind="open-pull-request", step="open-pr", execution_number=1, ordinal=0
    )


def _marker_text() -> str:
    return format_attempt_marker(_marker())


def _seed_intent(ledger: RunLedger, body: str, revision: str) -> None:
    ledger.open_attempt(ATTEMPT, effective_configuration={"workflow": WORKFLOW_ID})
    ledger.record_step_effect_intent(
        ATTEMPT,
        "open-pr",
        1,
        0,
        rendered_payload=f"open-pull-request {ATTEMPT}: Add a greeting from {revision}\n{body}",
        expected_target={
            "operation": "open-pull-request",
            "base_branch": BASE_BRANCH,
            "head_branch": "agent/implement/42/1-work",
            "revision": revision,
            "draft": False,
            "title": "Add a greeting",
            "project_id": GITLAB_PROJECT_ID,
            "project_path": GITLAB_PROJECT_PATH,
            "description": body,
        },
    )


def _seed_branch(host: _FakeGitLabHost, branch: str, sha: str) -> None:
    host.client.branches[branch] = sha


def _seed_mr(
    host: _FakeGitLabHost,
    *,
    branch: str,
    marker_text: str,
    iid: int,
    state: str = "opened",
    author_id: int = AGENT_GITLAB_ID,
    head_sha: str | None = None,
    target_branch: str = BASE_BRANCH,
    description: str | None = None,
) -> dict[str, Any]:
    mr: dict[str, Any] = {
        "iid": iid,
        "id": 1000 + iid,
        "project_id": GITLAB_PROJECT_ID,
        "source_project_id": GITLAB_PROJECT_ID,
        "target_project_id": GITLAB_PROJECT_ID,
        "source_branch": branch,
        "target_branch": target_branch,
        "title": "Add a greeting",
        "description": description
        if description is not None
        else f"[PROJ-42]({SITE_URL}/browse/PROJ-42)\n\ndoc\n\n---\nfooter\n{marker_text}",
        "state": state,
        "author": {"id": author_id, "username": "agent" if author_id == AGENT_GITLAB_ID else "other"},
        "sha": head_sha or "e" * 40,
        "created_at": "2026-10-01T00:00:00.000Z",
        "labels": [],
        "draft": False,
        "work_in_progress": False,
    }
    host.client.mrs.append(mr)
    return mr


def _git(*args: str, cwd: Path) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", cwd=repo)
    _git("config", "user.email", "t@t.t", cwd=repo)
    _git("config", "user.name", "t", cwd=repo)
    (repo / "doc.txt").write_text("doc\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "seed", cwd=repo)
    return _git("rev-parse", "HEAD", cwd=repo)


def _init_bare(bare: Path) -> None:
    _git("init", "-q", "--bare", str(bare), cwd=bare.parent)


def _workspace_git(repo: Path, bare: Path) -> AttemptWorkspaceGit:
    return AttemptWorkspaceGit(
        repo, "agent", "1+agent@users.noreply.github.com", BareRepoRemote(repo, bare)
    )


def _open_kwargs(
    repo: Path,
    bare: Path,
    tracker: _FakeJiraTracker,
    host: _FakeGitLabHost,
    ledger: RunLedger,
    document: str,
    *,
    revision: str,
    gate: Any | None = None,
) -> dict[str, Any]:
    from coding_agent.runtime.step_operations import ValidationRegistry as _VR

    _seed_document(ledger, document)
    branch = "agent/implement/42/1-work"
    base_revision = _git("rev-parse", "HEAD", cwd=repo)
    registry = _VR()
    return {
        "context": PublicationContext(
            attempt_id=ATTEMPT,
            workflow_id=WORKFLOW_ID,
            input_number=42,
            config_digest=CONFIG_DIGEST,
            inputs=tracker,  # type: ignore[arg-type]
            code_host=host,  # type: ignore[arg-type]
            with_body="process.done.document",
            with_requires=(),
            validation_registry=registry,
            gate=gate if gate is not None else _ok_gate(),
            claim_active=True,
            ledger=ledger,
            step_id="open-pr",
            seq=1,
        ),
        "git": _workspace_git(repo, bare),
        "issue_title": "Add a greeting",
        "branches": PullRequestBranches(
            attempt_branch=branch,
            base_branch=BASE_BRANCH,
            base_revision=base_revision,
        ),
        "claimed": ClaimedRevision(),
        "draft": False,
    }


def _seed_document(ledger: RunLedger, text: str) -> None:
    if not ledger.has_attempt(ATTEMPT):
        ledger.open_attempt(ATTEMPT, effective_configuration={"workflow": WORKFLOW_ID})
    ledger.open_step_execution(ATTEMPT, "process", 1)
    ledger.end_step_execution(
        ATTEMPT, "process", 1, result="done", payload={"document": text}
    )


# --- 1. Safe replay: positive evidence, bindings/Claim/gate/source-SHA ---


def test_recovery_create_posts_once_with_live_source_sha(tmp_path: Path) -> None:
    """One safe replay posts once after bindings/Claim/gate/source-SHA rechecks."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        revision = "a" * 40
        _seed_intent(ledger, "doc", revision)
        _seed_branch(host, "agent/implement/42/1-work", revision)
        intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert intent is not None
        settled = settle_step_effect(
            inputs=tracker,  # type: ignore[arg-type]
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            intent=intent,
            number=42,
            input_type="issue",
            gate=_ok_gate(),
            claim_active=True,
        )
        assert settled == "performed"
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        assert record.status == "receipt"
        assert record.remote_id is not None
        assert host.client.posts == 1
        # Both provider bindings were rechecked via the complete paginated
        # list (scope=all/state=all) and the pinned project pin.
        assert any("scope=all" in c and "state=all" in c for c in host.client.calls)
    finally:
        ledger.close()


def test_withdrawn_gate_prevents_create(tmp_path: Path) -> None:
    """Withdrawal settles the durable intent as not-performed with no create."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        revision = "b" * 40
        _seed_intent(ledger, "doc", revision)
        _seed_branch(host, "agent/implement/42/1-work", revision)
        intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert intent is not None
        settled = settle_step_effect(
            inputs=tracker,  # type: ignore[arg-type]
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            intent=intent,
            number=42,
            input_type="issue",
            gate=_withdrawn_gate(),
            claim_active=True,
        )
        assert settled == "not-performed"
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        assert record.status == "not-performed"
        assert "withdrawn" in (record.rendered_payload or "")
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_absent_claim_prevents_create(tmp_path: Path) -> None:
    """An absent Claim settles the durable intent as not-performed."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        revision = "c" * 40
        _seed_intent(ledger, "doc", revision)
        _seed_branch(host, "agent/implement/42/1-work", revision)
        intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert intent is not None
        settled = settle_step_effect(
            inputs=tracker,  # type: ignore[arg-type]
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            intent=intent,
            number=42,
            input_type="issue",
            gate=_ok_gate(),
            claim_active=False,
        )
        assert settled == "not-performed"
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        assert record.status == "not-performed"
        assert "withdrawn" in (record.rendered_payload or "")
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_moved_source_ref_prevents_create(tmp_path: Path) -> None:
    """A moved source ref settles the durable intent as not-performed."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        revision = "d" * 40
        _seed_intent(ledger, "doc", revision)
        _seed_branch(host, "agent/implement/42/1-work", "e" * 40)
        intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert intent is not None
        settled = settle_step_effect(
            inputs=tracker,  # type: ignore[arg-type]
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            intent=intent,
            number=42,
            input_type="issue",
            gate=_ok_gate(),
            claim_active=True,
        )
        assert settled == "not-performed"
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        assert record.status == "not-performed"
        assert "moved" in (record.rendered_payload or "")
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_missing_source_ref_prevents_create(tmp_path: Path) -> None:
    """A missing source ref settles the durable intent as not-performed."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        revision = "f" * 40
        _seed_intent(ledger, "doc", revision)
        # No branch seeded: the branches API returns 404.
        intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert intent is not None
        settled = settle_step_effect(
            inputs=tracker,  # type: ignore[arg-type]
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            intent=intent,
            number=42,
            input_type="issue",
            gate=_ok_gate(),
            claim_active=True,
        )
        assert settled == "not-performed"
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        assert record.status == "not-performed"
        assert "missing" in (record.rendered_payload or "")
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_binding_mismatch_prevents_create(tmp_path: Path) -> None:
    """A moved provider binding settles the durable intent as not-performed."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        host.project_path = "other/project"
        revision = "a" * 40
        _seed_intent(ledger, "doc", revision)
        _seed_branch(host, "agent/implement/42/1-work", revision)
        intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert intent is not None
        settled = settle_step_effect(
            inputs=tracker,  # type: ignore[arg-type]
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            intent=intent,
            number=42,
            input_type="issue",
            gate=_ok_gate(),
            claim_active=True,
        )
        assert settled == "not-performed"
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        assert record.status == "not-performed"
        assert host.client.posts == 0
    finally:
        ledger.close()


# --- 2. Conflict: re-lookup after 409, own vs foreign ---


def test_conflict_reveals_original_write(tmp_path: Path) -> None:
    """A 409 that reveals our own write recovers it with no second MR."""

    host = _FakeGitLabHost()
    marker_text = _marker_text()
    _seed_mr(host, branch="agent/implement/42/1-work", marker_text=marker_text, iid=7)
    # Direct host create hits the existing open MR: 409 re-lookup recovers it.
    recovered = host.open_pull_request(
        title="Add a greeting",
        head_branch="agent/implement/42/1-work",
        base_branch=BASE_BRANCH,
        body=f"[PROJ-42]({SITE_URL}/browse/PROJ-42)\n\ndoc\n\n---\nfooter\n{marker_text}",
        draft=False,
        marker=_marker(),
    )
    assert recovered.number == 7
    assert recovered.url == f"{INSTANCE_URL}/{GITLAB_PROJECT_PATH}/-/merge_requests/7"
    assert host.client.posts == 0


def test_open_collision_reports_foreign_iid_and_url(tmp_path: Path) -> None:
    """An open collision on the branch pair errors with IID/URL, preserving it."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        revision = "a" * 40
        _seed_intent(ledger, "doc", revision)
        _seed_branch(host, "agent/implement/42/1-work", revision)
        # Foreign open MR on the intended pair: missing marker under the
        # pinned account (same author, no marker).
        _seed_mr(
            host,
            branch="agent/implement/42/1-work",
            marker_text="no-marker-here",
            iid=8,
            description="foreign body without marker",
        )
        intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert intent is not None
        settled = settle_step_effect(
            inputs=tracker,  # type: ignore[arg-type]
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            intent=intent,
            number=42,
            input_type="issue",
            gate=_ok_gate(),
            claim_active=True,
        )
        assert settled == "not-performed"
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        assert record.status == "not-performed"
        assert "!8" in (record.rendered_payload or "")
        assert f"{INSTANCE_URL}/{GITLAB_PROJECT_PATH}/-/merge_requests/8" in (record.rendered_payload or "")
        assert host.client.posts == 0
        # The foreign merge request is preserved.
        assert any(m.get("iid") == 8 for m in host.client.mrs)
    finally:
        ledger.close()


def test_copied_marker_under_other_account_is_foreign(tmp_path: Path) -> None:
    """A copied marker under another account is not our receipt."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        revision = "a" * 40
        _seed_intent(ledger, "doc", revision)
        _seed_branch(host, "agent/implement/42/1-work", revision)
        marker_text = _marker_text()
        _seed_mr(
            host,
            branch="agent/implement/42/1-work",
            marker_text=marker_text,
            iid=9,
            author_id=9999,
        )
        intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert intent is not None
        settled = settle_step_effect(
            inputs=tracker,  # type: ignore[arg-type]
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            intent=intent,
            number=42,
            input_type="issue",
            gate=_ok_gate(),
            claim_active=True,
        )
        assert settled == "not-performed"
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        assert "!9" in (record.rendered_payload or "")
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_different_marker_under_pinned_account_is_foreign(tmp_path: Path) -> None:
    """A different marker under the pinned account is not our receipt."""

    host = _FakeGitLabHost()
    other = format_attempt_marker(
        AttemptMarker(
            attempt="implement#99/1",
            kind="open-pull-request",
            step="open-pr",
            execution_number=1,
            ordinal=0,
        )
    )
    _seed_mr(host, branch="agent/implement/42/1-work", marker_text=other, iid=10)
    found = host.find_pull_request("agent/implement/42/1-work", _marker())
    assert found is None
    collision = host.find_open_on_branch_pair("agent/implement/42/1-work", BASE_BRANCH)
    assert collision is not None
    assert collision.number == 10


# --- 3. Closed/merged/retargeted recovery ---


def test_closed_match_recovers_with_reversal(tmp_path: Path) -> None:
    """A human-closed match recovers IID/URL/state and reports a reversal."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        revision = "a" * 40
        _seed_intent(ledger, "doc", revision)
        # Source ref moved after close: recovery still finds the MR.
        _seed_branch(host, "agent/implement/42/1-work", "b" * 40)
        marker_text = _marker_text()
        _seed_mr(
            host,
            branch="agent/implement/42/1-work",
            marker_text=marker_text,
            iid=11,
            state="closed",
            head_sha=revision,
        )
        intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert intent is not None
        settled = settle_step_effect(
            inputs=tracker,  # type: ignore[arg-type]
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            intent=intent,
            number=42,
            input_type="issue",
            gate=_ok_gate(),
            claim_active=True,
        )
        assert settled == "receipt"
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        assert record.status == "receipt"
        assert record.remote_id == "11"
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_merged_match_recovers_observed_result(tmp_path: Path) -> None:
    """A merged match recovers its IID/URL without a second MR."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        revision = "a" * 40
        _seed_intent(ledger, "doc", revision)
        marker_text = _marker_text()
        _seed_mr(
            host,
            branch="agent/implement/42/1-work",
            marker_text=marker_text,
            iid=12,
            state="merged",
            head_sha=revision,
        )
        intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert intent is not None
        settled = settle_step_effect(
            inputs=tracker,  # type: ignore[arg-type]
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            intent=intent,
            number=42,
            input_type="issue",
            gate=_ok_gate(),
            claim_active=True,
        )
        assert settled == "receipt"
        assert ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0) is not None
        assert ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0).remote_id == "12"  # type: ignore[union-attr]
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_retargeted_match_records_retargeting(tmp_path: Path) -> None:
    """A retargeted match recovers and records the retarget through forward path."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        marker_text = format_attempt_marker(
            AttemptMarker(
                attempt=ATTEMPT, kind="open-pull-request", step="open-pr", execution_number=1, ordinal=0
            )
        )
        _seed_mr(
            host,
            branch="agent/implement/42/1-work",
            marker_text=marker_text,
            iid=13,
            target_branch="other-base",
            head_sha=head,
        )
        host.client.branches["agent/implement/42/1-work"] = head
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, tracker, host, ledger, "doc", revision=head)
        )
        assert outcome.result == "already-open"
        assert outcome.pull_number == 13
        assert outcome.facts.get("retargeted") is True
        assert outcome.facts.get("base_branch") == "other-base"
    finally:
        ledger.close()


def test_closed_forward_reports_reversal_and_preserves(tmp_path: Path) -> None:
    """Forward already-open on a closed MR reports reversal and preserves it."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        marker_text = format_attempt_marker(
            AttemptMarker(
                attempt=ATTEMPT, kind="open-pull-request", step="open-pr", execution_number=1, ordinal=0
            )
        )
        _seed_mr(
            host,
            branch="agent/implement/42/1-work",
            marker_text=marker_text,
            iid=14,
            state="closed",
            head_sha=head,
        )
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, tracker, host, ledger, "doc", revision=head)
        )
        assert outcome.result == "already-open"
        assert outcome.pull_number == 14
        assert outcome.facts.get("reversal") is True
        assert host.client.posts == 0
        assert len(host.client.mrs) == 1
    finally:
        ledger.close()


# --- 4. Startup settlement outside the Workflow graph ---


def _workflow_for_recovery() -> Any:
    from coding_agent.workflow.schema import (
        Agent,
        AttemptCeiling,
        InputDecl,
        RouteTarget,
        Workflow,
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


def _seed_archived_intent(ledger: RunLedger, body: str, revision: str) -> None:
    """Seed the exact forward intent under the archived configuration."""
    from support.effective_config import full_effective_configuration

    ledger.open_attempt(
        ATTEMPT,
        effective_configuration=full_effective_configuration(_workflow_for_recovery()),
    )
    ledger.set_attempt_state(ATTEMPT, "claim-confirmed")
    ledger.record_step_effect_intent(
        ATTEMPT,
        "open-pr",
        1,
        0,
        rendered_payload=f"open-pull-request {ATTEMPT}: Add a greeting from {revision}\n{body}",
        expected_target={
            "operation": "open-pull-request",
            "base_branch": BASE_BRANCH,
            "head_branch": "agent/implement/42/1-work",
            "revision": revision,
            "draft": False,
            "title": "Add a greeting",
            "project_id": GITLAB_PROJECT_ID,
            "project_path": GITLAB_PROJECT_PATH,
            "description": body,
        },
    )


def test_startup_settlement_finalises_safe_replay_outside_graph(tmp_path: Path) -> None:
    """Restart settles a safe create and finalises with no graph, steps or model."""
    from support.fake_step_tracker import FakeStepTracker

    tracker = FakeStepTracker(agent_id=1001)
    host = _FakeGitLabHost()
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        revision = "c" * 40
        _seed_archived_intent(ledger, "doc", revision)
        _seed_branch(host, "agent/implement/42/1-work", revision)
        recovered = recover_attempt(
            inputs=tracker,
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            attempt_id=ATTEMPT,
            number=42,
            input_type="issue",
            selection_label="agent:implement",
            end_labels_for={},
        )
        assert recovered.finished is True
        assert (recovered.outcome, recovered.reason) == ("interrupted", "process-loss")
        assert host.client.posts == 1
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        assert record.status == "receipt"
        assert record.remote_id is not None
        assert ledger.get_attempt(ATTEMPT).state == "finished"
        # A repeated restart replays the receipt: the write never repeats.
        repeated = recover_attempt(
            inputs=tracker,
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            attempt_id=ATTEMPT,
            number=42,
            input_type="issue",
            selection_label="agent:implement",
            end_labels_for={},
        )
        assert repeated.finished is True
        assert host.client.posts == 1
    finally:
        ledger.close()


def test_uncertain_dispatch_stays_unresolved_across_restarts(tmp_path: Path) -> None:
    """A transport failure after possible dispatch leaves the intent open twice."""
    from support.fake_step_tracker import FakeStepTracker

    tracker = FakeStepTracker(agent_id=1001)
    host = _FakeGitLabHost()
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        revision = "d" * 40
        _seed_archived_intent(ledger, "doc", revision)
        _seed_branch(host, "agent/implement/42/1-work", revision)
        original_request = host.client.request

        def _fail_once(method: str, path: str, **kwargs: Any) -> Any:
            _ = (method, path, kwargs)
            raise ConnectionError("in-flight request")

        host.client.request = _fail_once  # type: ignore[method-assign]
        for _ in range(2):
            with pytest.raises(Exception, match="in-flight"):
                recover_attempt(
                    inputs=tracker,
                    code_host=host,  # type: ignore[arg-type]
                    ledger=ledger,
                    attempt_id=ATTEMPT,
                    number=42,
                    input_type="issue",
                    selection_label="agent:implement",
                    end_labels_for={},
                )
            pending = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
            assert pending is not None
            assert pending.status == "intent"
            assert ledger.get_attempt(ATTEMPT).state == "claim-confirmed"
            assert ledger.get_outcome(ATTEMPT) is None
        assert host.client.posts == 0
        host.client.request = original_request  # type: ignore[method-assign]
    finally:
        ledger.close()


def test_incomplete_lookup_stays_unresolved_across_restarts(tmp_path: Path) -> None:
    """A failed receipt-lookup page leaves the intent open across restarts."""
    from support.fake_step_tracker import FakeStepTracker

    tracker = FakeStepTracker(agent_id=1001)
    host = _FakeGitLabHost()
    host.client.fail_pages = {1}
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        revision = "e" * 40
        _seed_archived_intent(ledger, "doc", revision)
        _seed_branch(host, "agent/implement/42/1-work", revision)
        for _ in range(2):
            with pytest.raises(Exception, match="500"):
                recover_attempt(
                    inputs=tracker,
                    code_host=host,  # type: ignore[arg-type]
                    ledger=ledger,
                    attempt_id=ATTEMPT,
                    number=42,
                    input_type="issue",
                    selection_label="agent:implement",
                    end_labels_for={},
                )
            pending = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
            assert pending is not None
            assert pending.status == "intent"
            assert ledger.get_attempt(ATTEMPT).state == "claim-confirmed"
            assert ledger.get_outcome(ATTEMPT) is None
        assert host.client.posts == 0
    finally:
        ledger.close()
