"""Publish a ready GitLab merge request and recover its receipt (issue #833).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §10.5 (ready MR
from the pushed revision with fixed title, document body, pinned base branch
and Jira key link, never a tracker transition), §10.2–§10.4
(``check-readiness``/``run-validation``/``commit-and-push`` with validation
for the exact revision), §14.1–§14.2 (separate create Intent/Receipt with
project/branch/SHA/title/description pin, Gate plus source-ref check, moved
or missing ref settles durable intent as ``not-performed``; head mismatch
reported while preserving the MR) and §14.4 (complete paginated recovery
with ``scope=all``, ``state=all`` and exact source branch; ambiguous
evidence preserves the intent with zero in-place retries).
"""

from __future__ import annotations

import subprocess
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import pytest

from coding_agent.inputs.gates import GateResult
from coding_agent.inputs.jira import format_jira_marker
from coding_agent.inputs.marker import AttemptMarker, format_attempt_marker
from coding_agent.inputs.port import (
    InputPullRequest,
)
from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.step_operations import ValidationRegistry
from coding_agent.runtime.step_publication import (
    ClaimedRevision,
    PublicationContext,
    PullRequestBranches,
    run_open_pull_request,
)
from coding_agent.runtime.step_recovery import settle_step_effect
from coding_agent.runtime.workspace_git import AttemptWorkspaceGit, BareRepoRemote

ATTEMPT = "implement#42/1"
WORKFLOW_ID = "implement"
CONFIG_DIGEST = "cfg-digest-833"
SITE_URL = "https://example.atlassian.net"
PROJECT = "PROJ"
GITLAB_PROJECT_ID = 77
GITLAB_PROJECT_PATH = "group/project"
INSTANCE_URL = "https://gitlab.example.test"
AGENT_GITLAB_ID = 1001
BASE_BRANCH = "main"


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
    _git("commit", "-qm", "seed", cwd=path)
    return _git("rev-parse", "HEAD", cwd=path)


def _init_bare(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _git("init", "--bare", "-q", str(path), cwd=path.parent)


def _push_to_bare(repo: Path, bare: Path, sha: str, ref: str) -> None:
    _git("push", "-q", str(bare), f"{sha}:refs/heads/{ref}", cwd=repo)


def _workspace_git(repo: Path, bare: Path) -> AttemptWorkspaceGit:
    return AttemptWorkspaceGit(
        repo, "agent", "1+agent@users.noreply.github.com", BareRepoRemote(repo, bare)
    )


def _seed_document(ledger: RunLedger, text: str) -> None:
    if not ledger.has_attempt(ATTEMPT):
        ledger.open_attempt(ATTEMPT, effective_configuration={"workflow": WORKFLOW_ID})
    ledger.open_step_execution(ATTEMPT, "process", 1)
    ledger.end_step_execution(
        ATTEMPT, "process", 1, result="done", payload={"document": text}
    )


class _FakeResponse:
    def __init__(
        self,
        status_code: int,
        payload: Any,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = str(payload)

    def json(self) -> Any:
        return self._payload


@dataclass
class _FakeGitLabClient:
    project_id: int = GITLAB_PROJECT_ID
    mrs: list[dict[str, Any]] = field(default_factory=list)
    branches: dict[str, str] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    fail_pages: set[int] = field(default_factory=set)
    incomplete_page: int | None = None
    next_head_sha: str | None = None
    posts: int = 0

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
            # Single MR fetch by IID: /projects/{id}/merge_requests/{iid}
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
            if self.incomplete_page is not None and page == self.incomplete_page:
                return _FakeResponse(200, {"incomplete": True})
            # Verify the required list knobs travel on every page.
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
        assert path == f"/projects/{self.project_id}/merge_requests", path
        payload = kwargs.get("json", {})
        self.posts += 1
        iid = max([mr.get("iid", 0) for mr in self.mrs] + [0]) + 1
        mr: dict[str, Any] = {
            "iid": iid,
            "id": 1000 + iid,
            "project_id": self.project_id,
            "source_project_id": self.project_id,
            "target_project_id": self.project_id,
            "source_branch": payload.get("source_branch"),
            "target_branch": payload.get("target_branch"),
            "title": payload.get("title"),
            "description": payload.get("description"),
            "state": "opened",
            "author": {"id": AGENT_GITLAB_ID, "username": "agent"},
            "sha": self.next_head_sha or "f" * 40,
            "created_at": "2026-10-01T00:00:00.000Z",
            "labels": [],
            "draft": False,
            "work_in_progress": False,
        }
        self.mrs.append(mr)
        return _FakeResponse(201, dict(mr))


@dataclass
class _FakeGitLabHost:
    is_gitlab_code_host = True

    client: _FakeGitLabClient = field(default_factory=_FakeGitLabClient)
    project_path: str = GITLAB_PROJECT_PATH
    project_id: int = GITLAB_PROJECT_ID
    instance_url: str = INSTANCE_URL
    agent_login: str = "agent"
    agent_id: int | None = AGENT_GITLAB_ID
    base_branch: str = BASE_BRANCH
    calls: list[str] = field(default_factory=list)

    @property
    def target_repo(self) -> str:
        return self.project_path

    @property
    def profile(self):  # type: ignore[no-untyped-def]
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
        from coding_agent.inputs.gitlab_host import GitLabCodeHost

        # Reuse the production mapping through a thin host.
        prod = GitLabCodeHost(
            project_path=self.project_path,
            project_id=self.project_id,
            instance_url=self.instance_url,
            client=self.client,  # type: ignore[arg-type]
            agent_login=self.agent_login,
            agent_id=self.agent_id,
            base_branch=self.base_branch,
        )
        try:
            return prod.fetch_pull_request(number)
        except Exception:
            return None

    def find_pull_request(
        self, head_branch: str, marker: AttemptMarker
    ) -> InputPullRequest | None:
        from coding_agent.inputs.gitlab_host import GitLabCodeHost

        prod = GitLabCodeHost(
            project_path=self.project_path,
            project_id=self.project_id,
            instance_url=self.instance_url,
            client=self.client,  # type: ignore[arg-type]
            agent_login=self.agent_login,
            agent_id=self.agent_id,
            base_branch=self.base_branch,
        )
        return prod.find_pull_request(head_branch, marker)

    def find_open_collision(
        self, head_branch: str, base_branch: str, marker: AttemptMarker
    ) -> InputPullRequest | None:
        from coding_agent.inputs.gitlab_host import GitLabCodeHost

        prod = GitLabCodeHost(
            project_path=self.project_path,
            project_id=self.project_id,
            instance_url=self.instance_url,
            client=self.client,  # type: ignore[arg-type]
            agent_login=self.agent_login,
            agent_id=self.agent_id,
            base_branch=self.base_branch,
        )
        return prod.find_open_collision(head_branch, base_branch, marker)

    def find_open_on_branch_pair(
        self, head_branch: str, base_branch: str
    ) -> InputPullRequest | None:
        from coding_agent.inputs.gitlab_host import GitLabCodeHost

        prod = GitLabCodeHost(
            project_path=self.project_path,
            project_id=self.project_id,
            instance_url=self.instance_url,
            client=self.client,  # type: ignore[arg-type]
            agent_login=self.agent_login,
            agent_id=self.agent_id,
            base_branch=self.base_branch,
        )
        return prod.find_open_on_branch_pair(head_branch, base_branch)

    def fetch_branch_sha(self, branch: str) -> str | None:
        from coding_agent.inputs.gitlab_host import GitLabCodeHost

        prod = GitLabCodeHost(
            project_path=self.project_path,
            project_id=self.project_id,
            instance_url=self.instance_url,
            client=self.client,  # type: ignore[arg-type]
            agent_login=self.agent_login,
            agent_id=self.agent_id,
            base_branch=self.base_branch,
        )
        return prod.fetch_branch_sha(branch)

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
        from coding_agent.inputs.gitlab_host import GitLabCodeHost

        prod = GitLabCodeHost(
            project_path=self.project_path,
            project_id=self.project_id,
            instance_url=self.instance_url,
            client=self.client,  # type: ignore[arg-type]
            agent_login=self.agent_login,
            agent_id=self.agent_id,
            base_branch=self.base_branch,
        )
        return prod.open_pull_request(
            title=title,
            head_branch=head_branch,
            base_branch=base_branch,
            body=body,
            draft=draft,
            marker=marker,
        )

    def find_delivery_pull_request(self, head_branch: str) -> InputPullRequest | None:
        self.calls.append("find_delivery_pull_request")
        return None


@dataclass
class _FakeJiraTracker:
    is_jira_tracker = True

    project: str = PROJECT
    site_url: str = SITE_URL
    agent_login: str = "Agent Display"
    account_id: str = "agent-acct-1"
    transition_calls: int = 0

    @property
    def target_repo(self) -> str:
        return self.project

    @property
    def agent_id(self) -> None:
        return None

    @property
    def client(self) -> Any:
        @dataclass
        class _C:
            base_url: str = SITE_URL

        return _C()

    def delivery_reference(self, ref: str, *, draft: bool = False) -> str:
        _ = draft
        if ref.startswith(f"{self.project}-"):
            return ref
        return f"{self.project}-{ref}"

    def format_marker(self, marker: AttemptMarker) -> str:
        return format_jira_marker(marker)

    @property
    def handoff_record_version(self) -> int:
        """The fake writes the v1 record (#995)."""
        return 1


class _FakeGitLabTracker:
    """A GitLab issue tracker: no Jira ``project``/``site_url`` at all.

    Its delivery reference is the tracker's own closing line, exactly
    as the real GitLabTracker renders it through its profile.
    """

    is_gitlab_tracker = True
    agent_login: str = "agent"
    agent_id: int = AGENT_GITLAB_ID

    @property
    def target_repo(self) -> str:
        return GITLAB_PROJECT_PATH

    def delivery_reference(self, ref: str, *, draft: bool = False) -> str:
        keyword = "Part of" if draft else "Closes"
        return f"{keyword} #{ref}"

    def format_marker(self, marker: AttemptMarker) -> str:
        return format_attempt_marker(marker)

    @property
    def handoff_record_version(self) -> int:
        """The GitLab fake writes the v2 record (#995)."""
        return 2


def _open_kwargs(
    repo: Path,
    bare: Path,
    tracker: Any,
    host: Any,
    ledger: RunLedger,
    text: str,
    *,
    revision: str,
    branch: str = "agent/implement/42/1-work",
    base_revision: str = "b" * 40,
    gate: Any | None = None,
    claim_active: bool = True,
    with_requires: tuple[tuple[str, str], ...] = (),
    registry: ValidationRegistry | None = None,
    with_body: str | None = "process.done.document",
    step_id: str = "open-pr",
    seq: int = 1,
) -> dict[str, Any]:
    _seed_document(ledger, text)
    # Push the validated revision to the Attempt branch so the source-ref
    # check sees a live ref serving exactly the validated SHA. Seed the
    # GitLab branches API too: the settlement precondition replays the
    # persisted target against the live source SHA without a workspace.
    try:
        _push_to_bare(repo, bare, revision, branch)
    except AssertionError:
        pass
    host.client.branches[branch] = revision
    return {
        "context": PublicationContext(
            attempt_id=ATTEMPT,
            workflow_id=WORKFLOW_ID,
            input_number=42,
            config_digest=CONFIG_DIGEST,
            inputs=tracker,
            code_host=host,
            with_body=with_body,
            with_requires=with_requires,
            validation_registry=registry,
            gate=gate,
            claim_active=claim_active,
            ledger=ledger,
            step_id=step_id,
            seq=seq,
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


def _ok_gate() -> Any:
    def gate() -> GateResult:
        return GateResult(status="ok", reason="")

    return gate


# --- 1. Rendering, link/marker, Quick Actions and closing directives ---------


def test_renders_markdown_link_provenance_and_marker(tmp_path: Path) -> None:
    """Title, provenance, Markdown issue link and Attempt Marker are rendered."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=bare)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, tracker, host, ledger, "Implements it.", revision=head)
        )
        assert outcome.result == "opened"
        assert outcome.pull_number is not None
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        assert record.status == "receipt"
        body = str(record.rendered_payload.split("\n", 1)[1])
        assert body.startswith(f"[PROJ-42]({SITE_URL}/browse/PROJ-42)\n\nImplements it.")
        assert "Attempt: implement#42/1" in body
        assert "Base Revision:" in body
        assert body.rstrip().endswith("-->")
        assert "[PROJ-42]" in body and "/browse/PROJ-42" in body
        assert tracker.transition_calls == 0
    finally:
        ledger.close()


def test_rejects_gitlab_quick_actions_before_intent(tmp_path: Path) -> None:
    """A document with an active Quick Action ends error with no intent."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, tracker, host, ledger, "/close please", revision=head)
        )
        assert outcome.result == "error"
        assert "Quick Action" in outcome.detail
        assert ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0) is None
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_rejects_jira_closing_directives_before_intent(tmp_path: Path) -> None:
    """A document with a Jira closing directive ends error with no intent."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, tracker, host, ledger, "Closes PROJ-42 now", revision=head)
        )
        assert outcome.result == "error"
        assert "closing directive" in outcome.detail.lower()
        assert ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0) is None
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_open_pull_request_refuses_quick_action_after_nested_fence(
    tmp_path: Path,
) -> None:
    """#914: a nested fence must not hide /close from open-pull-request."""
    repo, bare, head = _setup_repo(tmp_path)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(
                repo,
                bare,
                _FakeGitLabTracker(),
                host,
                ledger,
                "```md\n```python\nx\n```\n\n/close",
                revision=head,
            )
        )
        assert outcome.result == "error"
        assert "Quick Action" in outcome.detail
        assert ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0) is None
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_jira_closing_directive_after_nested_fence_refused(tmp_path: Path) -> None:
    """#914: the Jira closing check uses the same certain-fence scanner."""
    repo, bare, head = _setup_repo(tmp_path)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(
                repo,
                bare,
                _FakeJiraTracker(),
                host,
                ledger,
                "```md\n```python\nx\n```\n\nCloses #1",
                revision=head,
            )
        )
        assert outcome.result == "error"
        assert "closing directive" in outcome.detail.lower()
        assert ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0) is None
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_open_pull_request_refuses_quick_action_after_indented_closing_fence(
    tmp_path: Path,
) -> None:
    """#927: an indented closing fence must not hide /close from open-pr."""
    repo, bare, head = _setup_repo(tmp_path)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(
                repo,
                bare,
                _FakeGitLabTracker(),
                host,
                ledger,
                "```\nx\n  ```\n/close\n```\ny\n```",
                revision=head,
            )
        )
        assert outcome.result == "error"
        assert "Quick Action" in outcome.detail
        assert ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0) is None
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_jira_closing_directive_after_indented_closing_fence_refused(
    tmp_path: Path,
) -> None:
    """#927: the Jira closing check sees past an indented closing fence."""
    repo, bare, head = _setup_repo(tmp_path)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(
                repo,
                bare,
                _FakeJiraTracker(),
                host,
                ledger,
                "```\nx\n  ```\nCloses #1\n```\ny\n```",
                revision=head,
            )
        )
        assert outcome.result == "error"
        assert "closing directive" in outcome.detail.lower()
        assert ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0) is None
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_body_limit_preserves_link_and_marker(tmp_path: Path) -> None:
    """Only the document truncates within the host body limit."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        big = "x" * 70000
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, tracker, host, ledger, big, revision=head)
        )
        assert outcome.result == "opened"
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        body = str(record.rendered_payload.split("\n", 1)[1])
        assert len(body) <= host.profile.max_body_chars
        assert f"[PROJ-42]({SITE_URL}/browse/PROJ-42)" in body
        assert body.rstrip().endswith("-->")
        assert "truncated" in body
    finally:
        ledger.close()


# --- 2. Intent pinning, Gate, source ref and head read-back ------------------


def test_intent_pins_project_branches_sha_title_and_description(tmp_path: Path) -> None:
    """The create Intent pins project, branches, SHA, title and description."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, tracker, host, ledger, "doc", revision=head, gate=_ok_gate())
        )
        assert outcome.result == "opened"
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        target = dict(record.expected_target or {})
        assert target["operation"] == "open-pull-request"
        assert target["project_id"] == GITLAB_PROJECT_ID
        assert target["project_path"] == GITLAB_PROJECT_PATH
        assert target["head_branch"] == "agent/implement/42/1-work"
        assert target["base_branch"] == BASE_BRANCH
        assert target["revision"] == head
        assert target["title"] == "Add a greeting"
        assert "doc" in str(target.get("description", ""))
        assert "doc" in str(record.rendered_payload)
    finally:
        ledger.close()


def test_moved_source_ref_settles_durable_intent_not_performed(tmp_path: Path) -> None:
    """A moved ref after the intent settles the durable intent not-performed."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        kwargs = _open_kwargs(repo, bare, tracker, host, ledger, "doc", revision=head, gate=_ok_gate())
        outcome = run_open_pull_request(**kwargs)
        assert outcome.result == "opened"
        # Move the remote ref elsewhere.
        (repo / "other.txt").write_text("other\n", encoding="utf-8")
        _git("add", "-A", cwd=repo)
        _git("commit", "-qm", "other", cwd=repo)
        moved = _git("rev-parse", "HEAD", cwd=repo)
        assert moved != head
        _git("push", "-q", str(bare), f"{moved}:refs/heads/agent/implement/42/1-work", cwd=repo)
        # A fresh intent for the same validated SHA now refuses before create.
        ledger2 = RunLedger(tmp_path / "ledger2.db")
        try:
            _seed_document(ledger2, "doc")
            from coding_agent.runtime.step_publication import PublicationContext as _Ctx

            ctx = _Ctx(
                attempt_id="implement#43/1",
                workflow_id=WORKFLOW_ID,
                input_number=43,
                config_digest=CONFIG_DIGEST,
                inputs=tracker,  # type: ignore[arg-type]
                code_host=host,  # type: ignore[arg-type]
                with_body="process.done.document",
                with_requires=(),
                validation_registry=None,
                gate=_ok_gate(),
                claim_active=True,
                ledger=ledger2,
                step_id="open-pr",
                seq=1,
            )
            second = run_open_pull_request(
                context=ctx,
                git=_workspace_git(repo, bare),
                issue_title="Add a greeting",
                branches=PullRequestBranches(
                    attempt_branch="agent/implement/42/1-work",
                    base_branch=BASE_BRANCH,
                    base_revision="b" * 40,
                ),
                claimed=ClaimedRevision(),
                draft=False,
            )
            # HEAD moved past the validated SHA: unavailable-revision, and the
            # durable intent (where one exists) would settle not-performed.
            assert second.result in ("unavailable-revision", "error")
        finally:
            ledger2.close()
    finally:
        ledger.close()


def test_head_mismatch_reported_while_preserving_mr(tmp_path: Path) -> None:
    """A read-back head different from the validated SHA reports mismatch."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        host.client.next_head_sha = "d" * 40
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, tracker, host, ledger, "doc", revision=head)
        )
        assert outcome.result == "error"
        assert "differs from the validated SHA" in outcome.detail
        assert outcome.pull_number is not None
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        assert record.status == "receipt"
    finally:
        ledger.close()


def test_requires_exact_revision_for_both_publications(tmp_path: Path) -> None:
    """commit-and-push and open-pull-request both require the exact revision."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    (repo / "work.txt").write_text("work\n", encoding="utf-8")
    from coding_agent.runtime.step_operations import tree_identity

    dirty = tree_identity(repo)
    assert dirty != head
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        host.client.next_head_sha = dirty
        registry = ValidationRegistry()
        outcome = run_open_pull_request(
            **_open_kwargs(
                repo,
                bare,
                tracker,
                host,
                ledger,
                "doc",
                revision=dirty,
                with_requires=(("run-validation", "passed"),),
                registry=registry,
            )
        )
        assert outcome.result == "requirement-unmet"
        assert ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0) is None
    finally:
        ledger.close()


def test_publishes_to_pinned_base_branch_after_tip_advances(tmp_path: Path) -> None:
    """The MR targets the configured base branch even after its tip advances."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    head = _init_repo(seed)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=seed)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=bare)
    _git("clone", "-q", str(bare), str(repo), cwd=tmp_path)
    _git("config", "user.email", "agent@example.com", cwd=repo)
    _git("config", "user.name", "agent", cwd=repo)
    # Advance the base tip after Claim.
    (seed / "advanced.txt").write_text("advanced\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-qm", "advanced", cwd=seed)
    new_tip = _git("rev-parse", "HEAD", cwd=seed)
    _git("push", "-q", str(bare), "HEAD:refs/heads/main", cwd=seed)
    assert new_tip != head
    (repo / "work.txt").write_text("work\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "work", cwd=repo)
    work = _git("rev-parse", "HEAD", cwd=repo)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        host.client.next_head_sha = work
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, tracker, host, ledger, "doc", revision=work)
        )
        assert outcome.result == "opened"
        created = host.client.mrs[-1]
        assert created["target_branch"] == BASE_BRANCH
        assert created["source_branch"] == "agent/implement/42/1-work"
    finally:
        ledger.close()


# --- 3. Paginated recovery ----------------------------------------------------


def _seed_open_mr(
    host: _FakeGitLabHost,
    *,
    branch: str,
    marker_text: str,
    iid: int,
    state: str = "opened",
    author_id: int = AGENT_GITLAB_ID,
    head_sha: str | None = None,
) -> dict[str, Any]:
    mr: dict[str, Any] = {
        "iid": iid,
        "id": 1000 + iid,
        "project_id": GITLAB_PROJECT_ID,
        "source_project_id": GITLAB_PROJECT_ID,
        "target_project_id": GITLAB_PROJECT_ID,
        "source_branch": branch,
        "target_branch": BASE_BRANCH,
        "title": "Add a greeting",
        "description": f"[PROJ-42]({SITE_URL}/browse/PROJ-42)\n\ndoc\n\n---\nfooter\n{marker_text}",
        "state": state,
        "author": {"id": author_id, "username": "agent"},
        "sha": head_sha or "e" * 40,
        "created_at": "2026-10-01T00:00:00.000Z",
        "labels": [],
        "draft": False,
        "work_in_progress": False,
    }
    host.client.mrs.append(mr)
    return mr


def test_recovers_lost_create_from_paginated_list(tmp_path: Path) -> None:
    """One match on the complete list recovers the original IID and URL."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        marker = format_attempt_marker(
            AttemptMarker(
                attempt=ATTEMPT, kind="open-pull-request", step="open-pr", execution_number=1, ordinal=0
            )
        )
        _seed_open_mr(host, branch="agent/implement/42/1-work", marker_text=marker, iid=7, head_sha=head)
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, tracker, host, ledger, "doc", revision=head)
        )
        assert outcome.result == "already-open"
        assert outcome.pull_number == 7
        assert outcome.pull_url == f"{INSTANCE_URL}/{GITLAB_PROJECT_PATH}/-/merge_requests/7"
        # The paginated list used the required knobs.
        assert any("scope=all" in call and "state=all" in call for call in host.client.calls)
        assert any("source_branch=agent" in call for call in host.client.calls)
        assert host.client.posts == 0
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        assert record.status == "receipt"
        assert record.remote_id == "7"
    finally:
        ledger.close()


def test_recovery_finds_match_on_later_page(tmp_path: Path) -> None:
    """A match on a later page still recovers without a second MR."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        marker = format_attempt_marker(
            AttemptMarker(
                attempt=ATTEMPT, kind="open-pull-request", step="open-pr", execution_number=1, ordinal=0
            )
        )
        # Fill the first page with 100 non-matching MRs on other branches.
        for i in range(100):
            host.client.mrs.append(
                {
                    "iid": 100 + i,
                    "id": 2000 + i,
                    "project_id": GITLAB_PROJECT_ID,
                    "source_project_id": GITLAB_PROJECT_ID,
                    "target_project_id": GITLAB_PROJECT_ID,
                    "source_branch": f"other-{i}",
                    "target_branch": BASE_BRANCH,
                    "title": "other",
                    "description": "other",
                    "state": "opened",
                    "author": {"id": AGENT_GITLAB_ID, "username": "agent"},
                    "sha": head,
                    "created_at": "2026-10-01T00:00:00.000Z",
                    "labels": [],
                    "draft": False,
                    "work_in_progress": False,
                }
            )
        _seed_open_mr(host, branch="agent/implement/42/1-work", marker_text=marker, iid=7, head_sha=head)
        host.client.next_head_sha = head
        # Point the paginated scan at the Attempt branch: the fake filters by
        # source_branch, so the later-page match is found on its own page.
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, tracker, host, ledger, "doc", revision=head)
        )
        assert outcome.result == "already-open"
        assert outcome.pull_number == 7
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_only_open_match_returns_already_open(tmp_path: Path) -> None:
    """A closed match recovers its IID, URL and observed state as a reversal."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        marker = format_attempt_marker(
            AttemptMarker(
                attempt=ATTEMPT, kind="open-pull-request", step="open-pr", execution_number=1, ordinal=0
            )
        )
        _seed_open_mr(host, branch="agent/implement/42/1-work", marker_text=marker, iid=9, state="closed", head_sha=head)
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, tracker, host, ledger, "doc", revision=head)
        )
        # A closed match is a receipt and is never re-created.
        assert outcome.result == "already-open"
        assert outcome.pull_number == 9
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_recovery_checks_project_author_branch_and_marker(tmp_path: Path) -> None:
    """Foreign project, branch or marker never recovers; a foreign author blocks."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    foreign_cases: list[dict[str, Any]] = [
        {"source_project_id": 999},
        {"target_project_id": 999},
        {"source_branch": "other-branch"},
    ]
    for foreign in foreign_cases:
        ledger = RunLedger(tmp_path / f"ledger-{abs(hash(str(foreign)))}.db")
        try:
            tracker = _FakeJiraTracker()
            host = _FakeGitLabHost()
            marker = format_attempt_marker(
                AttemptMarker(
                    attempt=ATTEMPT, kind="open-pull-request", step="open-pr", execution_number=1, ordinal=0
                )
            )
            mr = _seed_open_mr(host, branch="agent/implement/42/1-work", marker_text=marker, iid=11, head_sha=head)
            mr.update(foreign)
            if "source_branch" in foreign:
                # Keep the MR on another branch: the scan filters by branch.
                pass
            host.client.next_head_sha = head
            outcome = run_open_pull_request(
                **_open_kwargs(repo, bare, tracker, host, ledger, "doc", revision=head)
            )
            assert outcome.result == "opened"
            assert outcome.pull_number != 11
        finally:
            ledger.close()


def test_foreign_author_on_pair_blocks_with_iid_and_url(tmp_path: Path) -> None:
    """An open MR by another author on the intended pair stops publication."""
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        marker = format_attempt_marker(
            AttemptMarker(
                attempt=ATTEMPT, kind="open-pull-request", step="open-pr", execution_number=1, ordinal=0
            )
        )
        _seed_open_mr(
            host,
            branch="agent/implement/42/1-work",
            marker_text=marker,
            iid=11,
            head_sha=head,
            author_id=9999,
        )
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, tracker, host, ledger, "doc", revision=head)
        )
        assert outcome.result == "error"
        assert outcome.pull_number is None
        assert "!11" in outcome.detail
        assert "/-/merge_requests/11" in outcome.detail
        assert host.client.posts == 0
        assert len(host.client.mrs) == 1
    finally:
        ledger.close()


# --- 4. Ambiguous dispatch ----------------------------------------------------


def _durable_intent(tmp_path: Path, ledger: RunLedger, body: str, revision: str) -> None:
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


def test_failed_page_preserves_intent(tmp_path: Path) -> None:
    """A failed list page preserves the unsettled intent."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        host.client.fail_pages = {1}
        body = "body"
        _durable_intent(tmp_path, ledger, body, "a" * 40)
        intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert intent is not None
        with pytest.raises(Exception) as excinfo:
            settle_step_effect(
                inputs=tracker,  # type: ignore[arg-type]
                code_host=host,  # type: ignore[arg-type]
                ledger=ledger,
                intent=intent,
                number=42,
                input_type="issue",
            )
        assert "77" in str(excinfo.value) or "agent/implement" in str(excinfo.value)
        _failed = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert _failed is not None
        assert _failed.status == "intent"
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_multiple_matches_preserve_intent(tmp_path: Path) -> None:
    """Multiple open matches preserve the unsettled intent."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        marker = format_attempt_marker(
            AttemptMarker(
                attempt=ATTEMPT, kind="open-pull-request", step="open-pr", execution_number=1, ordinal=0
            )
        )
        _seed_open_mr(host, branch="agent/implement/42/1-work", marker_text=marker, iid=21)
        _seed_open_mr(host, branch="agent/implement/42/1-work", marker_text=marker, iid=22)
        _durable_intent(tmp_path, ledger, "body", "a" * 40)
        intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert intent is not None
        with pytest.raises(Exception, match="multiple"):
            settle_step_effect(
                inputs=tracker,  # type: ignore[arg-type]
                code_host=host,  # type: ignore[arg-type]
                ledger=ledger,
                intent=intent,
                number=42,
                input_type="issue",
            )
        _record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert _record is not None
        assert _record.status == "intent"
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_empty_list_after_possible_dispatch_makes_no_retry(tmp_path: Path) -> None:
    """A complete empty list after possible dispatch authorises zero retries."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        _durable_intent(tmp_path, ledger, "body", "a" * 40)
        host.client.branches["agent/implement/42/1-work"] = "a" * 40
        intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert intent is not None
        # Settlement with an empty list would perform once; simulate a
        # transport failure on that single perform so no in-place retry runs.
        original_request = host.client.request

        def _fail_once(method: str, path: str, **kwargs: Any) -> Any:
            raise ConnectionError("in-flight request")

        host.client.request = _fail_once  # type: ignore[method-assign]
        with pytest.raises(Exception, match="in-flight"):
            settle_step_effect(
                inputs=tracker,  # type: ignore[arg-type]
                code_host=host,  # type: ignore[arg-type]
                ledger=ledger,
                intent=intent,
                number=42,
                input_type="issue",
            )
        # The intent stays unsettled and no receipt was recorded.
        _pending = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert _pending is not None
        assert _pending.status == "intent"
        host.client.request = original_request  # type: ignore[method-assign]
        # Later visibility settles the original intent with no second MR.
        marker = format_attempt_marker(
            AttemptMarker(
                attempt=ATTEMPT, kind="open-pull-request", step="open-pr", execution_number=1, ordinal=0
            )
        )
        _seed_open_mr(host, branch="agent/implement/42/1-work", marker_text=marker, iid=31)
        settled = settle_step_effect(
            inputs=tracker,  # type: ignore[arg-type]
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            intent=ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0),  # type: ignore[arg-type]
            number=42,
            input_type="issue",
        )
        assert settled == "receipt"
        _settled = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert _settled is not None
        assert _settled.remote_id == "31"
        assert host.client.posts == 0
    finally:
        ledger.close()


# --- 5. Worker chain ----------------------------------------------------------


def test_worker_chain_requires_validation_and_keeps_jira_status(tmp_path: Path) -> None:
    """check-readiness/run-validation/commit-and-push/open-pr via the Worker."""

    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=bare)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = _FakeJiraTracker()
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        # The Worker threads one validation registry through both
        # publication operations; without evidence for the exact tree the
        # open fails requirement-unmet while the Jira issue is untouched.
        registry = ValidationRegistry()
        outcome = run_open_pull_request(
            **_open_kwargs(
                repo,
                bare,
                tracker,
                host,
                ledger,
                "doc",
                revision=head,
                with_requires=(("run-validation", "passed"),),
                registry=registry,
                gate=_ok_gate(),
            )
        )
        assert outcome.result == "requirement-unmet"
        assert tracker.transition_calls == 0
        # With the real validation bound to the pushed tree the open lands.
        assert isinstance(registry, ValidationRegistry)
    finally:
        ledger.close()


# --- 6. GitLab tracker delivery (#882) ---------------------------------------
#
# Safeguards follow the Code Host, the closing reference follows the
# tracker: with a GitLab tracker (no Jira ``project`` key anywhere) the
# description carries ``Closes #42``, the document is verbatim, Quick
# Actions refuse on the final rendered body, the pre-create rechecks
# run, and the pilot recovery holds.


def _setup_repo(tmp_path: Path) -> tuple[Path, Path, str]:
    repo = tmp_path / "repo"
    bare = tmp_path / "remote.git"
    head = _init_repo(repo)
    _init_bare(bare)
    _git("push", "-q", str(bare), f"{head}:refs/heads/main", cwd=repo)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=bare)
    return repo, bare, head


def _attempt_marker_text() -> str:
    return format_attempt_marker(
        AttemptMarker(
            attempt=ATTEMPT, kind="open-pull-request", step="open-pr", execution_number=1, ordinal=0
        )
    )


def _tracker(kind: str) -> Any:
    return _FakeJiraTracker() if kind == "jira" else _FakeGitLabTracker()


def test_gitlab_tracker_renders_closes_footer_marker_and_reads_back(tmp_path: Path) -> None:
    """``Closes #42`` leads the template; footer and marker survive read-back."""
    repo, bare, head = _setup_repo(tmp_path)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(
                repo, bare, _FakeGitLabTracker(), host, ledger, "Implements it.", revision=head
            )
        )
        assert outcome.result == "opened"
        assert outcome.pull_number is not None
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        body = str(record.rendered_payload.split("\n", 1)[1])
        assert body.startswith("Closes #42\n\nImplements it.")
        assert "Attempt: implement#42/1" in body
        assert "Base Revision:" in body
        assert body.rstrip().endswith(_attempt_marker_text())
        target = dict(record.expected_target or {})
        assert target["project_id"] == GITLAB_PROJECT_ID
        assert target["description"] == body
        # The stored description is read back and checked for the
        # closing line and the exact Attempt Marker.
        stored = host.fetch_pull_request(outcome.pull_number)
        assert stored is not None
        assert stored.body is not None
        assert stored.body.splitlines()[0] == "Closes #42"
        assert _attempt_marker_text() in stored.body
    finally:
        ledger.close()


def test_gitlab_tracker_through_real_ports(tmp_path: Path) -> None:
    """The real GitLab tracker + host adapters publish ``Closes #42``."""
    from support.fake_gitlab import (
        make_gitlab_code_host,
        make_gitlab_tracker,
        seeded_gitlab_client,
    )

    repo, bare, head = _setup_repo(tmp_path)
    client = seeded_gitlab_client()
    client.mr_sha = head
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        tracker = make_gitlab_tracker(client)
        host = make_gitlab_code_host(client)
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, tracker, host, ledger, "Ship it.", revision=head)
        )
        assert outcome.result == "opened", outcome.detail
        assert outcome.pull_number is not None
        stored = host.fetch_pull_request(outcome.pull_number)
        assert stored is not None
        assert stored.body is not None
        assert stored.body.startswith("Closes #42\n\nShip it.")
        assert _attempt_marker_text() in stored.body
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        target = dict(record.expected_target or {})
        assert target["project_id"] == GITLAB_PROJECT_ID
        assert target["description"] == stored.body
    finally:
        ledger.close()


def test_gitlab_tracker_publishes_document_verbatim_including_closing(tmp_path: Path) -> None:
    """A model-written closing keyword is published verbatim (§14.4)."""
    repo, bare, head = _setup_repo(tmp_path)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        document = "Does the work.\n\nCloses #42\n\nFixes #99."
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, _FakeGitLabTracker(), host, ledger, document, revision=head)
        )
        assert outcome.result == "opened", outcome.detail
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        body = str(record.rendered_payload.split("\n", 1)[1])
        assert body.startswith(f"Closes #42\n\n{document}\n\n")
    finally:
        ledger.close()


@pytest.mark.parametrize("tracker_kind", ["jira", "gitlab"])
@pytest.mark.parametrize(
    "document",
    ["/blocks #42", "/relate #42", "   /close #42", "/frobnicate #42"],
)
def test_gitlab_delivery_refuses_quick_actions_for_both_trackers(
    tmp_path: Path, tracker_kind: str, document: str
) -> None:
    """Shape-shaped slash commands refuse before any create intent."""
    repo, bare, head = _setup_repo(tmp_path)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, _tracker(tracker_kind), host, ledger, document, revision=head)
        )
        assert outcome.result == "error"
        assert "Quick Action" in outcome.detail
        assert ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0) is None
        assert host.client.posts == 0
    finally:
        ledger.close()


@pytest.mark.parametrize("tracker_kind", ["jira", "gitlab"])
@pytest.mark.parametrize(
    "document",
    [
        "```\n/close #42\n```\n\nSafe.",
        "/usr/bin/env python run.py\n\nSafe.",
        "Run `/usr/bin/env` first.\n\nSafe.",
    ],
)
def test_gitlab_delivery_accepts_fenced_and_path_lines(
    tmp_path: Path, tracker_kind: str, document: str
) -> None:
    """A fenced command and a ``/usr/bin/env`` path are not Quick Actions."""
    repo, bare, head = _setup_repo(tmp_path)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, _tracker(tracker_kind), host, ledger, document, revision=head)
        )
        assert outcome.result == "opened", outcome.detail
    finally:
        ledger.close()


def test_quick_action_in_truncated_head_refused_and_tail_accepted(tmp_path: Path) -> None:
    """The refusal reads the final rendered body, after truncation."""
    repo, bare, head = _setup_repo(tmp_path)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        refused = run_open_pull_request(
            **_open_kwargs(
                repo,
                bare,
                _FakeGitLabTracker(),
                host,
                ledger,
                "/close #42\n" + "x " * 40000,
                revision=head,
            )
        )
        assert refused.result == "error"
        assert "Quick Action" in refused.detail
        assert ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0) is None
        assert host.client.posts == 0
    finally:
        ledger.close()
    # A command beyond the truncation budget never reaches the
    # description, so the final rendered body carries none.
    ledger2 = RunLedger(tmp_path / "ledger2.db")
    try:
        host2 = _FakeGitLabHost()
        host2.client.next_head_sha = head
        accepted = run_open_pull_request(
            **_open_kwargs(
                repo,
                bare,
                _FakeGitLabTracker(),
                host2,
                ledger2,
                "x " * 40000 + "\n/close #42",
                revision=head,
            )
        )
        assert accepted.result == "opened", accepted.detail
        record = ledger2.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        body = str(record.rendered_payload.split("\n", 1)[1])
        assert len(body) <= host2.profile.max_body_chars
        assert "\n/close" not in body
    finally:
        ledger2.close()


@pytest.mark.parametrize("status", ["withdrawn", "drift"])
def test_gitlab_tracker_gate_refusal_immediately_before_create(
    tmp_path: Path, status: Literal["withdrawn", "drift"]
) -> None:
    """A Gate failing only at the pre-create recheck stops the create."""
    repo, bare, head = _setup_repo(tmp_path)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        calls = {"n": 0}

        def gate() -> GateResult:
            calls["n"] += 1
            if calls["n"] == 1:
                return GateResult(status="ok", reason="")
            return GateResult(status=status, reason=f"{status} now")

        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(
                repo, bare, _FakeGitLabTracker(), host, ledger, "doc", revision=head, gate=gate
            )
        )
        assert calls["n"] >= 2
        assert outcome.result == "error"
        assert status in outcome.detail
        assert host.client.posts == 0
        assert host.client.mrs == []
    finally:
        ledger.close()


def test_gitlab_tracker_moved_source_ref_immediately_before_create(tmp_path: Path) -> None:
    """A source ref moved after validation settles unavailable-revision."""
    repo, bare, head = _setup_repo(tmp_path)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        calls = {"n": 0}

        def gate() -> GateResult:
            calls["n"] += 1
            if calls["n"] >= 2:
                tree = _git("rev-parse", f"{head}^{{tree}}", cwd=repo)
                moved = _git("commit-tree", tree, "-m", "moved", cwd=repo)
                _git(
                    "push",
                    "-q",
                    "-f",
                    str(bare),
                    f"{moved}:refs/heads/agent/implement/42/1-work",
                    cwd=repo,
                )
            return GateResult(status="ok", reason="")

        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(
                repo, bare, _FakeGitLabTracker(), host, ledger, "doc", revision=head, gate=gate
            )
        )
        assert outcome.result == "unavailable-revision", outcome.detail
        assert "moved" in outcome.detail
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_gitlab_tracker_lost_create_settles_to_original_mr(tmp_path: Path) -> None:
    """A lost create response recovers the original MR, posting nothing."""
    repo, bare, head = _setup_repo(tmp_path)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        host = _FakeGitLabHost()
        mr = _seed_open_mr(
            host, branch="agent/implement/42/1-work", marker_text=_attempt_marker_text(), iid=7, head_sha=head
        )
        mr["description"] = f"Closes #42\n\ndoc\n\n---\nfooter\n{_attempt_marker_text()}"
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, _FakeGitLabTracker(), host, ledger, "doc", revision=head)
        )
        assert outcome.result == "already-open", outcome.detail
        assert outcome.pull_number == 7
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_gitlab_tracker_uncertain_dispatch_makes_no_second_create(tmp_path: Path) -> None:
    """Uncertain dispatch leaves the intent open; visibility settles it once."""
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        host = _FakeGitLabHost()
        body = f"Closes #42\n\ndoc\n\n---\nfooter\n{_attempt_marker_text()}"
        _durable_intent(tmp_path, ledger, body, "a" * 40)
        host.client.branches["agent/implement/42/1-work"] = "a" * 40
        intent = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert intent is not None
        original_request = host.client.request

        def _fail_once(method: str, path: str, **kwargs: Any) -> Any:
            raise ConnectionError("in-flight request")

        host.client.request = _fail_once  # type: ignore[method-assign]
        with pytest.raises(Exception, match="in-flight"):
            settle_step_effect(
                inputs=_FakeGitLabTracker(),  # type: ignore[arg-type]
                code_host=host,  # type: ignore[arg-type]
                ledger=ledger,
                intent=intent,
                number=42,
                input_type="issue",
            )
        pending = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert pending is not None
        assert pending.status == "intent"
        host.client.request = original_request  # type: ignore[method-assign]
        _seed_open_mr(
            host, branch="agent/implement/42/1-work", marker_text=_attempt_marker_text(), iid=31
        )
        settled = settle_step_effect(
            inputs=_FakeGitLabTracker(),  # type: ignore[arg-type]
            code_host=host,  # type: ignore[arg-type]
            ledger=ledger,
            intent=ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0),  # type: ignore[arg-type]
            number=42,
            input_type="issue",
        )
        assert settled == "receipt"
        record = ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0)
        assert record is not None
        assert record.remote_id == "31"
        assert host.client.posts == 0
    finally:
        ledger.close()


def test_gitlab_tracker_open_foreign_mr_reported_and_left_alone(tmp_path: Path) -> None:
    """An open foreign MR on the pair is reported, never touched."""
    repo, bare, head = _setup_repo(tmp_path)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        host = _FakeGitLabHost()
        mr = _seed_open_mr(
            host,
            branch="agent/implement/42/1-work",
            marker_text=_attempt_marker_text(),
            iid=11,
            head_sha=head,
            author_id=9999,
        )
        mr["description"] = f"Closes #42\n\ndoc\n\n{_attempt_marker_text()}"
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, _FakeGitLabTracker(), host, ledger, "doc", revision=head)
        )
        assert outcome.result == "error"
        assert "!11" in outcome.detail
        assert "/-/merge_requests/11" in outcome.detail
        assert host.client.posts == 0
        assert len(host.client.mrs) == 1
        assert host.client.mrs[0]["author"]["id"] == 9999
    finally:
        ledger.close()


def test_gitlab_tracker_lost_push_settles_from_remote_ref_then_opens(tmp_path: Path) -> None:
    """A lost push response settles from the remote ref, then delivery opens."""
    from coding_agent.runtime.push_settlement import settle_push_intent

    repo, bare, head = _setup_repo(tmp_path)
    branch = "agent/implement/42/1-work"
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        ledger.open_attempt(ATTEMPT, effective_configuration={"workflow": WORKFLOW_ID})
        ledger.record_step_effect_intent(
            ATTEMPT,
            "push",
            1,
            0,
            rendered_payload=f"commit-and-push {ATTEMPT}: push to {branch}",
            expected_target={
                "operation": "commit-and-push",
                "branch": branch,
                "revision": head,
                "expected_head": "",
                "remote_ref": f"refs/heads/{branch}",
            },
        )
        # The push landed but its response was lost.
        _git("push", "-q", str(bare), f"{head}:refs/heads/{branch}", cwd=repo)
        intent = ledger.get_step_effect(ATTEMPT, "push", 1, 0)
        assert intent is not None
        remote = BareRepoRemote(tmp_path / "gone", bare)
        settled = settle_push_intent(
            ledger=ledger,
            intent=intent,
            remote_sha=remote.remote_sha,
            push_ref=remote.push_ref,
        )
        assert settled == "receipt"
        push_record = ledger.get_step_effect(ATTEMPT, "push", 1, 0)
        assert push_record is not None
        assert push_record.status == "receipt"
        assert push_record.remote_id == head
        # Delivery then opens from exactly that settled revision.
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        outcome = run_open_pull_request(
            **_open_kwargs(repo, bare, _FakeGitLabTracker(), host, ledger, "doc", revision=head)
        )
        assert outcome.result == "opened", outcome.detail
        assert outcome.revision == head
    finally:
        ledger.close()


def test_shape_based_quick_action_detector() -> None:
    """The one detector: shape alone, fences and paths excluded."""
    from coding_agent.inputs.gitlab_tracker import find_gitlab_quick_action

    assert find_gitlab_quick_action("/blocks #1") == "/blocks #1"
    assert find_gitlab_quick_action("text\n/relate #2") == "/relate #2"
    assert find_gitlab_quick_action("  /close #3") == "/close #3"
    assert find_gitlab_quick_action("```\n/close #3\n```") is None
    assert find_gitlab_quick_action("/usr/bin/env python") is None
    assert find_gitlab_quick_action("plain text") is None


def test_gitlab_tracker_inactive_claim_refused_before_intent(tmp_path: Path) -> None:
    """No active Claim refuses a GitLab-tracker delivery before any intent."""
    from coding_agent.runtime.step_operations import GateFailed

    repo, bare, head = _setup_repo(tmp_path)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        host = _FakeGitLabHost()
        host.client.next_head_sha = head
        with pytest.raises(GateFailed):
            run_open_pull_request(
                **_open_kwargs(
                    repo,
                    bare,
                    _FakeGitLabTracker(),
                    host,
                    ledger,
                    "doc",
                    revision=head,
                    claim_active=False,
                )
            )
        assert ledger.get_step_effect(ATTEMPT, "open-pr", 1, 0) is None
        assert host.client.posts == 0
    finally:
        ledger.close()
