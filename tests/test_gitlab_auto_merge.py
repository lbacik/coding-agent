"""GitLab-only ``enable-auto-merge`` on the delivery merge request (#998).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §10.9
(GitLab: ``auto_merge: true`` with the pinned ``sha``, sent only while a
pipeline of that exact head exists and has not finished, in a project that
requires pipeline success; a human cancellation in the notes is never
re-created),
§14.2 (ambiguous writes settle from a fresh read, exactly one PUT) and
§14.4 (status mapping).

The real ``GitLabCodeHost`` runs over a fake transport client; the
publication/driver tests wrap that real adapter so the whole
worker-to-recovery path is exercised with no network.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import urllib.parse
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import requests
from support.effective_config import full_effective_configuration
from support.fake_step_tracker import FakeStepTracker

from coding_agent.gitlab.client import GitLabClient
from coding_agent.inputs.claim import ClaimConfig, ConfirmedClaim
from coding_agent.inputs.errors import (
    CredentialFailure,
    RateLimitExhausted,
    StepTrackerError,
)
from coding_agent.inputs.gitlab_host import GitLabCodeHost
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.port import (
    AutoMergeState,
    AutoMergeUnavailable,
    InputPullRequest,
)
from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.effects.driver import EffectContext
from coding_agent.runtime.effects.modules import AutoMergeEffect, AutoMergeTarget
from coding_agent.runtime.graph.workflow_graph import WorkflowResult
from coding_agent.runtime.step_publication import run_enable_auto_merge
from coding_agent.runtime.step_recovery import settle_step_effect
from coding_agent.runtime.workspace_git import AttemptWorkspaceGit, BareRepoRemote
from coding_agent.worker.halt_policy import HaltPolicy
from coding_agent.worker.run import (
    WorkerLoopConfig,
    _poll_handle_unfinished_attempts,
    _PollState,
    _PollSweepDecision,
)
from coding_agent.workflow.schema import (
    Agent,
    AttemptCeiling,
    InputDecl,
    RouteTarget,
    Workflow,
    WorkflowStep,
)

ATTEMPT = "implement#7/1"
WORKFLOW_ID = "implement"
CONFIG_DIGEST = "cfg-digest-1"
ATTEMPT_BRANCH = "agent/implement/7/1-greeting"
HEAD = "a" * 40
OTHER_HEAD = "b" * 40
PROJECT_ID = 77
AGENT_ID = 1001
IID = 5


def _response(
    status_code: int,
    payload: Any,
    headers: dict[str, str] | None = None,
) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(payload).encode()
    response.headers.update(headers or {})
    return response


@dataclass
class _FakeGitLabClient(GitLabClient):
    """Stateful fake GitLab transport for the auto-merge endpoints."""

    mr: dict[str, Any] = field(default_factory=dict)
    project: dict[str, Any] = field(default_factory=dict)
    notes: list[dict[str, Any]] = field(default_factory=list)
    notes_page_size: int = 100
    puts: list[dict[str, Any]] = field(default_factory=list)
    put_paths: list[str] = field(default_factory=list)
    put_status: int | None = None
    put_mode: str = "ok"
    put_response_body: dict[str, Any] | None = None
    user_status: int = 200
    user_raises: bool = False
    mr_read_fails: bool = False
    mr_read_status: int | None = None
    put_raises: Exception | None = None
    on_put: Callable[[], None] | None = None
    receipt_read_failure_pending: bool = False

    def __post_init__(self) -> None:
        super().__init__(
            "test-token", base_url="https://gitlab.example.test/api/v4"
        )
        if not self.mr:
            self.mr = {
                "iid": IID,
                "state": "opened",
                "sha": HEAD,
                "squash": False,
                "merge_when_pipeline_succeeds": False,
                "draft": False,
                "work_in_progress": False,
                "source_branch": ATTEMPT_BRANCH,
                "target_branch": "main",
                "title": "Add a greeting",
                "description": "body",
                "author": {"id": AGENT_ID, "username": "agent-bot"},
                "head_pipeline": {"status": "running", "sha": HEAD},
            }
        if not self.project:
            self.project = {
                "id": PROJECT_ID,
                "only_allow_merge_if_pipeline_succeeds": True,
                "squash_option": "default_off",
            }

    def _parse(self, path: str) -> tuple[str, dict[str, str]]:
        if "?" in path:
            base, qs = path.split("?", 1)
            return base, dict(urllib.parse.parse_qsl(qs))
        return path, {}

    def get(self, path: str, **kwargs: Any) -> requests.Response:
        _ = kwargs
        base, query = self._parse(path)
        if base == "/user":
            if self.user_raises:
                raise requests.ConnectionError("no route to /user")
            return _response(self.user_status, {"id": AGENT_ID})
        if base == f"/projects/{PROJECT_ID}":
            return _response(200, dict(self.project))
        if base.endswith("/notes"):
            page = int(query.get("page", "1"))
            size = self.notes_page_size
            start = (page - 1) * size
            batch = [dict(n) for n in self.notes[start : start + size]]
            headers: dict[str, str] = {}
            if start + size < len(self.notes):
                headers["X-Next-Page"] = str(page + 1)
            else:
                headers["X-Next-Page"] = ""
            return _response(200, batch, headers)
        if base == f"/projects/{PROJECT_ID}/merge_requests/{IID}":
            if self.mr_read_status is not None:
                return _response(self.mr_read_status, {"message": "read refused"})
            if self.mr_read_fails:
                return _response(500, {"message": "boom"})
            return _response(200, dict(self.mr))
        return _response(404, {"message": "404 Not Found"})

    def request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        if method == "GET":
            return self.get(path, **kwargs)
        assert method == "PUT", method
        payload = kwargs.get("json", {})
        self.puts.append(dict(payload))
        self.put_paths.append(path)
        if self.on_put is not None:
            self.on_put()
        if self.put_raises is not None:
            raise self.put_raises
        if self.put_status is not None:
            return _response(self.put_status, {"message": "refused"})
        if not path.endswith("/merge"):
            # MR-update PUT: a bool ``squash`` applies exactly as sent.
            if type(payload.get("squash")) is bool:
                self.mr["squash"] = payload["squash"]
            return _response(200, dict(self.mr))
        if self.put_mode in ("ok", "500_after_landed", "unconfirmed_landed"):
            self.mr["merge_when_pipeline_succeeds"] = True
            # GitLab's merge endpoint applies ``squash`` only when true
            # (``update(squash: ...) if params[:squash]``): ``false`` or an
            # absent value leaves the merge request's current value.
            if payload.get("squash") is True:
                self.mr["squash"] = True
        if self.put_mode == "500_after_landed" or self.put_mode == "500":
            if self.put_mode == "500":
                self.mr["merge_when_pipeline_succeeds"] = False
            return _response(500, {"message": "boom"})
        if self.put_mode in ("unconfirmed_ok", "unconfirmed_landed"):
            if self.put_mode == "unconfirmed_ok":
                self.mr["merge_when_pipeline_succeeds"] = False
            return _response(200, {})
        if self.put_response_body is not None:
            return _response(200, dict(self.put_response_body))
        return _response(200, dict(self.mr))


def _host(client: _FakeGitLabClient) -> GitLabCodeHost:
    return GitLabCodeHost(
        project_path="group/project",
        project_id=PROJECT_ID,
        instance_url="https://gitlab.example.test",
        client=client,
        agent_login="agent-bot",
        agent_id=AGENT_ID,
        base_branch="main",
        sleep=lambda _seconds: None,
        now=lambda: 0.0,
    )


def _human_note() -> dict[str, Any]:
    return {
        "system": True,
        "author": {"id": 2002, "username": "human"},
        "body": "disabled auto merge",
    }


def _agent_note() -> dict[str, Any]:
    return {
        "system": True,
        "author": {"id": AGENT_ID, "username": "agent-bot"},
        "body": "enabled auto merge",
    }


# --- fetch_auto_merge -------------------------------------------------------


def test_fetch_auto_merge_none_when_off() -> None:
    host = _host(_FakeGitLabClient())
    assert host.fetch_auto_merge(IID) is None


def test_fetch_auto_merge_enabled_method_from_squash() -> None:
    client = _FakeGitLabClient()
    client.mr["merge_when_pipeline_succeeds"] = True
    client.mr["squash"] = True
    state = _host(client).fetch_auto_merge(IID)
    assert state is not None and state.enabled and state.merge_method == "squash"
    client.mr["squash"] = False
    state = _host(client).fetch_auto_merge(IID)
    assert state is not None and state.enabled and state.merge_method == "merge"


def test_fetch_auto_merge_merged() -> None:
    client = _FakeGitLabClient()
    client.mr["state"] = "merged"
    state = _host(client).fetch_auto_merge(IID)
    assert state is not None and state.merged and not state.enabled


def test_fetch_auto_merge_failed_read_is_error_not_none() -> None:
    client = _FakeGitLabClient()
    client.mr_read_fails = True
    with pytest.raises(StepTrackerError):
        _host(client).fetch_auto_merge(IID)


def test_fetch_auto_merge_malformed_fields_are_error() -> None:
    client = _FakeGitLabClient()
    client.mr["merge_when_pipeline_succeeds"] = "yes"
    with pytest.raises(StepTrackerError):
        _host(client).fetch_auto_merge(IID)
    client2 = _FakeGitLabClient()
    client2.mr["merge_when_pipeline_succeeds"] = True
    client2.mr["squash"] = "yes"
    with pytest.raises(StepTrackerError):
        _host(client2).fetch_auto_merge(IID)


# --- enable_auto_merge: happy path and pipeline gate ------------------------


def test_enable_sends_exact_body_with_sha() -> None:
    client = _FakeGitLabClient()
    state = _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert state.enabled and state.merge_method == "squash"
    assert client.puts == [{"auto_merge": True, "sha": HEAD, "squash": True}]


def test_enable_merge_method_sends_squash_false() -> None:
    client = _FakeGitLabClient()
    state = _host(client).enable_auto_merge(IID, "merge", sha=HEAD)
    assert state.enabled
    assert client.puts == [{"auto_merge": True, "sha": HEAD, "squash": False}]


@pytest.mark.parametrize(
    "option,method,expected_squash",
    [
        ("never", "merge", False),
        ("always", "squash", True),
        ("default_on", "squash", True),
        ("default_on", "merge", False),
        ("default_off", "squash", True),
        ("default_off", "merge", False),
    ],
)
def test_squash_option_method_matrix_reaches_put(
    option: str, method: str, expected_squash: bool
) -> None:
    """Each real ``squash_option`` reaches the PUT on this squash-off MR.

    ``never`` refuses squash and ``always`` refuses merge (covered by the
    refusal tests below); with the MR's own ``squash`` off, ``merge`` is
    honoured because the PUT leaves it off (#1017).
    """
    client = _FakeGitLabClient()
    client.project["squash_option"] = option
    state = _host(client).enable_auto_merge(IID, method, sha=HEAD)
    assert state.enabled and state.merge_method == method
    assert client.puts == [
        {"auto_merge": True, "sha": HEAD, "squash": expected_squash}
    ]


@pytest.mark.parametrize(
    "status",
    ["created", "waiting_for_resource", "preparing", "pending", "scheduled", "running"],
)
def test_qualifying_pipeline_states_reach_put(status: str) -> None:
    """A pipeline that exists and has not finished qualifies (§10.9)."""
    client = _FakeGitLabClient()
    client.mr["head_pipeline"] = {"status": status, "sha": HEAD}
    state = _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert state.enabled
    assert client.puts == [{"auto_merge": True, "sha": HEAD, "squash": True}]


@pytest.mark.parametrize(
    "status",
    [
        "success",
        "failed",
        "canceled",
        "skipped",
        "canceling",
        "manual",
        "waiting_for_callback",
    ],
)
def test_non_qualifying_pipeline_states_send_no_put(status: str) -> None:
    """Finished/canceling/manual/waiting pipelines refuse with no PUT."""
    client = _FakeGitLabClient()
    client.mr["head_pipeline"] = {"status": status, "sha": HEAD}
    with pytest.raises(AutoMergeUnavailable):
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert client.puts == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c.mr.__setitem__("head_pipeline", {"status": "success", "sha": HEAD}),
        lambda c: c.mr.__setitem__("head_pipeline", None),
        lambda c: c.mr.__setitem__(
            "head_pipeline", {"status": "running", "sha": OTHER_HEAD}
        ),
        lambda c: c.project.__setitem__(
            "only_allow_merge_if_pipeline_succeeds", False
        ),
        lambda c: c.project.__setitem__("squash_option", "never"),
        lambda c: c.mr.__setitem__("sha", OTHER_HEAD),
    ],
)
def test_pipeline_gate_refusals_send_no_put(mutate: Any) -> None:
    """Finished/missing/mismatched pipeline, setting off, never+squash,
    and a moved head all end ``unavailable`` with no PUT (§10.9 option 1)."""
    client = _FakeGitLabClient()
    mutate(client)
    with pytest.raises(AutoMergeUnavailable):
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert client.puts == []


def test_always_squash_option_refuses_merge_method() -> None:
    client = _FakeGitLabClient()
    client.project["squash_option"] = "always"
    with pytest.raises(AutoMergeUnavailable):
        _host(client).enable_auto_merge(IID, "merge", sha=HEAD)
    assert client.puts == []


def test_rebase_and_missing_sha_refused() -> None:
    client = _FakeGitLabClient()
    with pytest.raises(AutoMergeUnavailable):
        _host(client).enable_auto_merge(IID, "rebase", sha=HEAD)
    assert client.puts == []
    with pytest.raises(StepTrackerError):
        _host(client).enable_auto_merge(IID, "squash")
    with pytest.raises(StepTrackerError):
        _host(client).enable_auto_merge(IID, "squash", sha="")
    assert client.puts == []


def test_malformed_project_and_pipeline_are_error() -> None:
    client = _FakeGitLabClient()
    client.project["only_allow_merge_if_pipeline_succeeds"] = "yes"
    with pytest.raises(StepTrackerError):
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    client2 = _FakeGitLabClient()
    client2.project["squash_option"] = "sometimes"
    with pytest.raises(StepTrackerError):
        _host(client2).enable_auto_merge(IID, "squash", sha=HEAD)
    client3 = _FakeGitLabClient()
    client3.mr["head_pipeline"] = {"status": "weird", "sha": HEAD}
    with pytest.raises(StepTrackerError):
        _host(client3).enable_auto_merge(IID, "squash", sha=HEAD)
    client4 = _FakeGitLabClient()
    client4.mr["head_pipeline"] = {"status": "running", "sha": 123}
    with pytest.raises(StepTrackerError):
        _host(client4).enable_auto_merge(IID, "squash", sha=HEAD)
    assert (
        client.puts == []
        and client2.puts == []
        and client3.puts == []
        and client4.puts == []
    )


def test_already_enabled_or_merged_settles_no_write() -> None:
    client = _FakeGitLabClient()
    client.mr["merge_when_pipeline_succeeds"] = True
    state = _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert state.already_enabled and state.enabled
    assert client.puts == []
    client2 = _FakeGitLabClient()
    client2.mr["state"] = "merged"
    # Already-landed settles before the method/sha refusal too.
    state2 = _host(client2).enable_auto_merge(IID, "rebase", sha="")
    assert state2.already_enabled and state2.merged
    assert client2.puts == []


# --- human cancellation probe ------------------------------------------------


def test_human_system_note_cancels_and_no_put() -> None:
    client = _FakeGitLabClient()
    client.notes = [_human_note()]
    with pytest.raises(AutoMergeUnavailable):
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert client.puts == []


def test_agent_system_note_does_not_cancel() -> None:
    client = _FakeGitLabClient()
    client.notes = [_agent_note(), {"system": False, "author": None}]
    state = _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert state.enabled
    assert len(client.puts) == 1


def test_cancellation_on_later_notes_page_is_seen() -> None:
    client = _FakeGitLabClient()
    client.notes = [_agent_note(), _human_note()]
    client.notes_page_size = 1
    assert _host(client).auto_merge_disabled_by_other(IID) is True
    with pytest.raises(AutoMergeUnavailable):
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert client.puts == []


def test_unattributable_system_note_is_error() -> None:
    client = _FakeGitLabClient()
    client.notes = [{"system": True, "author": None}]
    with pytest.raises(StepTrackerError):
        _host(client).auto_merge_disabled_by_other(IID)


# --- PUT status mapping -------------------------------------------------------


@pytest.mark.parametrize("status", [405, 422, 409])
def test_put_unavailable_statuses(status: int) -> None:
    client = _FakeGitLabClient()
    client.put_status = status
    with pytest.raises(AutoMergeUnavailable):
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert len(client.puts) == 1


def test_put_403_permission_is_unavailable() -> None:
    client = _FakeGitLabClient()
    client.put_status = 403
    with pytest.raises(AutoMergeUnavailable):
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)


def test_put_401_probe_succeeds_is_unavailable() -> None:
    client = _FakeGitLabClient()
    client.put_status = 401
    client.user_status = 200
    with pytest.raises(AutoMergeUnavailable):
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)


def test_put_401_probe_inconclusive_is_error() -> None:
    client = _FakeGitLabClient()
    client.put_status = 401
    client.user_raises = True
    with pytest.raises(StepTrackerError):
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)


def test_put_401_credential_confirmed_propagates() -> None:
    client = _FakeGitLabClient()
    client.put_status = 401
    client.user_status = 401
    with pytest.raises(CredentialFailure):
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)


def test_put_429_rate_limit_handling() -> None:
    client = _FakeGitLabClient()
    client.put_status = 429
    with pytest.raises(RateLimitExhausted):
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)


def test_put_other_4xx_is_error() -> None:
    client = _FakeGitLabClient()
    client.put_status = 400
    with pytest.raises(StepTrackerError) as excinfo:
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert not excinfo.value.ambiguous_write


def test_put_500_is_ambiguous_transient() -> None:
    client = _FakeGitLabClient()
    client.put_mode = "500"
    with pytest.raises(StepTrackerError) as excinfo:
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert excinfo.value.transient and excinfo.value.ambiguous_write
    # The merge endpoint is excluded from blind transport retry: one PUT.
    assert len(client.puts) == 1


def test_put_connection_error_is_ambiguous() -> None:
    client = _FakeGitLabClient()
    client.put_raises = requests.ConnectionError("dropped")
    with pytest.raises(StepTrackerError) as excinfo:
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert excinfo.value.transient and excinfo.value.ambiguous_write


def test_unconfirmed_2xx_landed_rereads_and_returns() -> None:
    client = _FakeGitLabClient()
    client.put_mode = "unconfirmed_landed"
    state = _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert state.enabled
    assert len(client.puts) == 1


def test_unconfirmed_2xx_not_landed_is_ambiguous_error() -> None:
    client = _FakeGitLabClient()
    client.put_mode = "unconfirmed_ok"
    with pytest.raises(StepTrackerError) as excinfo:
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert excinfo.value.ambiguous_write
    assert len(client.puts) == 1


# --- squash gate and merge-response verification (#1017) ----------------------


def test_fake_merge_put_false_does_not_clear_true_squash() -> None:
    """The fake mirrors GitLab: the merge endpoint ignores ``squash: false``."""
    client = _FakeGitLabClient()
    client.mr["squash"] = True
    merge_path = f"/projects/{PROJECT_ID}/merge_requests/{IID}/merge"
    response = client.request("PUT", merge_path, json={"squash": False})
    assert response.status_code == 200
    assert client.mr["squash"] is True
    assert client.put_paths == [merge_path]
    # The MR-update PUT (no ``/merge`` suffix) applies the bool as sent.
    update_path = f"/projects/{PROJECT_ID}/merge_requests/{IID}"
    response = client.request("PUT", update_path, json={"squash": False})
    assert response.status_code == 200
    assert client.mr["squash"] is False
    assert client.put_paths == [merge_path, update_path]


@pytest.mark.parametrize("option", ["default_on", "default_off"])
def test_merge_method_refused_no_put_when_mr_squash_true(option: str) -> None:
    """#1017: ``merge`` cannot be honoured while the MR will squash."""
    client = _FakeGitLabClient()
    client.project["squash_option"] = option
    client.mr["squash"] = True
    with pytest.raises(AutoMergeUnavailable) as excinfo:
        _host(client).enable_auto_merge(IID, "merge", sha=HEAD)
    assert "squash" in str(excinfo.value)
    assert client.puts == []
    assert client.put_paths == []


@pytest.mark.parametrize("squash_value", ["yes", 1, None])
def test_merge_method_malformed_squash_is_error_no_put(squash_value: Any) -> None:
    client = _FakeGitLabClient()
    if squash_value is None:
        del client.mr["squash"]
    else:
        client.mr["squash"] = squash_value
    with pytest.raises(StepTrackerError) as excinfo:
        _host(client).enable_auto_merge(IID, "merge", sha=HEAD)
    assert not excinfo.value.ambiguous_write
    assert client.puts == []


def test_merge_method_squash_false_mr_sends_one_merge_put() -> None:
    client = _FakeGitLabClient()
    client.mr["squash"] = False
    state = _host(client).enable_auto_merge(IID, "merge", sha=HEAD)
    assert state.enabled and state.merge_method == "merge"
    assert client.puts == [{"auto_merge": True, "sha": HEAD, "squash": False}]
    merge_path = f"/projects/{PROJECT_ID}/merge_requests/{IID}/merge"
    assert client.put_paths == [merge_path]


@pytest.mark.parametrize("mr_squash", [True, False])
def test_squash_method_unchanged_for_any_mr_squash(mr_squash: bool) -> None:
    client = _FakeGitLabClient()
    client.mr["squash"] = mr_squash
    state = _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert state.enabled and state.merge_method == "squash"
    assert client.puts == [{"auto_merge": True, "sha": HEAD, "squash": True}]


@pytest.mark.parametrize(
    "method,response_squash",
    [("merge", True), ("squash", False)],
)
def test_2xx_response_squash_mismatch_is_ambiguous(
    method: str, response_squash: bool
) -> None:
    client = _FakeGitLabClient()
    client.put_response_body = {
        "state": "opened",
        "merge_when_pipeline_succeeds": True,
        "squash": response_squash,
    }
    with pytest.raises(StepTrackerError) as excinfo:
        _host(client).enable_auto_merge(IID, method, sha=HEAD)
    assert excinfo.value.ambiguous_write
    assert excinfo.value.method == "PUT"
    assert len(client.puts) == 1


def test_2xx_merged_response_squash_mismatch_is_ambiguous() -> None:
    client = _FakeGitLabClient()
    client.put_response_body = {
        "state": "merged",
        "merge_when_pipeline_succeeds": False,
        "squash": True,
    }
    with pytest.raises(StepTrackerError) as excinfo:
        _host(client).enable_auto_merge(IID, "merge", sha=HEAD)
    assert excinfo.value.ambiguous_write
    assert len(client.puts) == 1


def test_2xx_merged_response_squash_match_confirms_merged() -> None:
    client = _FakeGitLabClient()
    client.put_response_body = {
        "state": "merged",
        "merge_when_pipeline_succeeds": False,
        "squash": False,
    }
    state = _host(client).enable_auto_merge(IID, "merge", sha=HEAD)
    assert state.merged and not state.enabled
    assert len(client.puts) == 1


def test_2xx_missing_squash_fallback_reread_confirms_merge() -> None:
    client = _FakeGitLabClient()
    client.put_mode = "unconfirmed_landed"
    state = _host(client).enable_auto_merge(IID, "merge", sha=HEAD)
    assert state.enabled and state.merge_method == "merge"
    assert len(client.puts) == 1


def test_2xx_nonbool_squash_fallback_reread_confirms_squash() -> None:
    client = _FakeGitLabClient()
    client.put_response_body = {
        "state": "opened",
        "merge_when_pipeline_succeeds": True,
        "squash": "yes",
    }
    state = _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert state.enabled and state.merge_method == "squash"
    assert len(client.puts) == 1


def test_2xx_missing_squash_fallback_mismatch_is_ambiguous() -> None:
    client = _FakeGitLabClient()
    client.put_mode = "unconfirmed_landed"
    # A concurrent actor flips squash after the read: the PUT landed
    # enabled-to-squash while ``merge`` was requested.
    client.on_put = lambda: client.mr.__setitem__("squash", True)
    with pytest.raises(StepTrackerError) as excinfo:
        _host(client).enable_auto_merge(IID, "merge", sha=HEAD)
    assert excinfo.value.ambiguous_write
    assert len(client.puts) == 1


def test_2xx_missing_squash_fallback_merged_confirms() -> None:
    client = _FakeGitLabClient()
    client.put_mode = "unconfirmed_landed"
    client.on_put = lambda: client.mr.__setitem__("state", "merged")
    state = _host(client).enable_auto_merge(IID, "merge", sha=HEAD)
    assert state.merged
    assert len(client.puts) == 1


def test_2xx_missing_squash_fallback_malformed_reread_is_ambiguous() -> None:
    client = _FakeGitLabClient()
    client.put_mode = "unconfirmed_landed"

    def _corrupt() -> None:
        client.mr["state"] = "weird"

    client.on_put = _corrupt
    with pytest.raises(StepTrackerError) as excinfo:
        _host(client).enable_auto_merge(IID, "merge", sha=HEAD)
    assert excinfo.value.ambiguous_write
    assert len(client.puts) == 1


def test_2xx_missing_squash_fallback_read_failure_is_ambiguous() -> None:
    client = _FakeGitLabClient()
    client.put_mode = "unconfirmed_ok"
    client.on_put = lambda: setattr(client, "mr_read_fails", True)
    with pytest.raises(StepTrackerError) as excinfo:
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert excinfo.value.ambiguous_write
    assert len(client.puts) == 1


def test_2xx_missing_squash_fallback_credential_failure_propagates() -> None:
    client = _FakeGitLabClient()
    client.put_mode = "unconfirmed_ok"

    def _expire() -> None:
        client.mr_read_status = 401
        client.user_status = 401

    client.on_put = _expire
    with pytest.raises(CredentialFailure):
        _host(client).enable_auto_merge(IID, "squash", sha=HEAD)
    assert len(client.puts) == 1


# --- publication / driver / recovery integration ------------------------------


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


def _pub_git(repo: Path) -> AttemptWorkspaceGit:
    bare = repo.parent / "pub-remote.git"
    if not bare.exists():
        subprocess.run(
            ["git", "init", "-q", "--bare", str(bare)],
            capture_output=True, check=True,
        )
    return AttemptWorkspaceGit(
        repo, "agent", "1+agent@users.noreply.github.com",
        BareRepoRemote(repo, bare),
    )


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[RunLedger]:
    handle = RunLedger(tmp_path / "state" / "run-ledger.sqlite3")
    yield handle
    handle.close()


class _GitLabDeliveryHost(FakeStepTracker):
    """Port-conformant fake whose auto-merge reads/writes use the real host."""

    is_gitlab_code_host = True
    project_id = PROJECT_ID

    def __init__(self, client: _FakeGitLabClient) -> None:
        super().__init__(agent_login="agent-bot", agent_id=AGENT_ID)
        self._fake_client = client
        self._gitlab_host = _host(client)

    def _pull(self) -> InputPullRequest:
        mr = self._fake_client.mr
        return InputPullRequest(
            number=IID,
            url=f"https://gitlab.example.test/group/project/-/merge_requests/{IID}",
            title=str(mr.get("title", "")),
            head_branch=str(mr.get("source_branch", "")),
            base_branch=str(mr.get("target_branch", "main")),
            body=str(mr.get("description", "")),
            state="open" if mr.get("state") == "opened" else str(mr.get("state")),
            author_login="agent-bot",
            author_id=AGENT_ID,
            draft=bool(mr.get("draft")),
            head_sha=str(mr.get("sha")) if mr.get("sha") else None,
            merged=mr.get("state") == "merged",
        )

    def find_delivery_pull_request(self, head_branch: str) -> InputPullRequest | None:
        if self._fake_client.mr.get("source_branch") == head_branch:
            return self._pull()
        return None

    def fetch_pull_request(self, number: int) -> InputPullRequest | None:
        client = self._fake_client
        if client.receipt_read_failure_pending and client.puts:
            # The post-PUT receipt read fails once, only after a PUT landed;
            # pre-write reads (no PUT yet) are unaffected.
            client.receipt_read_failure_pending = False
            return None
        return self._pull() if number == IID else None

    def fetch_auto_merge(self, number: int) -> Any:
        return self._gitlab_host.fetch_auto_merge(number)

    def enable_auto_merge(
        self, number: int, merge_method: str, *, sha: str | None = None
    ) -> Any:
        return self._gitlab_host.enable_auto_merge(number, merge_method, sha=sha)

    def auto_merge_disabled_by_other(self, number: int) -> bool:
        return self._gitlab_host.auto_merge_disabled_by_other(number)


def _run(
    tmp_path: Path,
    client: _FakeGitLabClient,
    ledger: RunLedger,
    *,
    with_method: str = "squash",
) -> Any:
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    client.mr["sha"] = head
    client.mr["head_pipeline"] = {"status": "running", "sha": head}
    if not ledger.has_attempt(ATTEMPT):
        ledger.open_attempt(ATTEMPT, effective_configuration={"workflow": WORKFLOW_ID})
    tracker = FakeStepTracker(agent_id=AGENT_ID)
    host = _GitLabDeliveryHost(client)
    outcome = run_enable_auto_merge(
        git=_pub_git(repo),
        attempt_id=ATTEMPT,
        workflow_id=WORKFLOW_ID,
        input_number=7,
        attempt_branch=ATTEMPT_BRANCH,
        config_digest=CONFIG_DIGEST,
        with_method=with_method,
        inputs=tracker,
        code_host=host,
        ledger=ledger,
        step_id="auto-merge",
        seq=1,
    )
    return outcome, head


def test_forward_happy_path_receipt_one_put(tmp_path: Path, ledger: RunLedger) -> None:
    client = _FakeGitLabClient()
    outcome, head = _run(tmp_path, client, ledger)
    assert outcome.result == "enabled"
    assert client.puts == [{"auto_merge": True, "sha": head, "squash": True}]
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None and record.status == "receipt"


def test_forward_already_enabled_no_put(tmp_path: Path, ledger: RunLedger) -> None:
    client = _FakeGitLabClient()
    client.mr["merge_when_pipeline_succeeds"] = True
    outcome, _head = _run(tmp_path, client, ledger)
    assert outcome.result == "already-enabled"
    assert client.puts == []
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None and record.status == "receipt"


def test_forward_human_cancellation_no_intent_no_put(
    tmp_path: Path, ledger: RunLedger
) -> None:
    client = _FakeGitLabClient()
    client.notes = [_human_note()]
    outcome, _head = _run(tmp_path, client, ledger)
    assert outcome.result == "already-enabled"
    assert client.puts == []
    assert ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0) is None


def test_500_after_landed_exactly_one_put_receipt(
    tmp_path: Path, ledger: RunLedger
) -> None:
    client = _FakeGitLabClient()
    client.put_mode = "500_after_landed"
    outcome, _head = _run(tmp_path, client, ledger)
    assert outcome.result in ("enabled", "already-enabled")
    assert len(client.puts) == 1
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None and record.status == "receipt"


def test_5xx_exhaustion_leaves_intent_open(tmp_path: Path, ledger: RunLedger) -> None:
    client = _FakeGitLabClient()
    client.put_mode = "500"
    outcome, _head = _run(tmp_path, client, ledger)
    assert outcome.result == "error"
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None and record.status == "intent"


def test_ambiguous_then_failing_lookup_leaves_intent_open(
    tmp_path: Path, ledger: RunLedger
) -> None:
    client = _FakeGitLabClient()
    client.on_put = lambda: setattr(client, "mr_read_fails", True)
    client.put_mode = "500"
    outcome, _head = _run(tmp_path, client, ledger)
    assert outcome.result == "error"
    assert len(client.puts) == 1
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None and record.status == "intent"


def test_cancellation_between_attempts_no_second_put(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """Ambiguous first PUT, then a human note: sticky, Intent open, 1 PUT."""
    client = _FakeGitLabClient()
    client.on_put = lambda: setattr(client, "notes", [_human_note()])
    client.put_mode = "500"
    outcome, _head = _run(tmp_path, client, ledger)
    assert outcome.result == "error"
    assert len(client.puts) == 1
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None and record.status == "intent"


def test_ambiguous_put_then_head_moves_recheck_refuses_sticky(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """Ambiguous 500 PUT, head moves: the retry recheck refuses stickily.

    The driver's ``refused-after-ambiguous-write`` branch (not a later
    adapter refusal) ends the step ``error`` after exactly one PUT, with
    the Intent still open and no not-performed row.
    """
    client = _FakeGitLabClient()

    def move_head() -> None:
        client.mr["sha"] = OTHER_HEAD
        client.mr["head_pipeline"] = {"status": "running", "sha": OTHER_HEAD}

    client.on_put = move_head
    client.put_mode = "500"
    outcome, _head = _run(tmp_path, client, ledger)
    assert outcome.result == "error"
    assert "refused-after-ambiguous-write" in outcome.detail
    assert len(client.puts) == 1
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None and record.status == "intent"


def test_failed_receipt_read_after_put_then_settlement_recovers_put_once(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """PUT lands but the receipt read fails: Intent open, one PUT, no receipt.

    Restoring the read settles the same Intent with the receipt recorded
    and still exactly one PUT.
    """
    client = _FakeGitLabClient()
    client.receipt_read_failure_pending = True
    outcome, _head = _run(tmp_path, client, ledger)
    assert outcome.result == "error"
    assert len(client.puts) == 1
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None and record.status == "intent"
    # Restore the read and settle the same Intent: receipt, no second PUT.
    client.receipt_read_failure_pending = False
    intent = record
    tracker = FakeStepTracker(agent_id=AGENT_ID)
    host = _GitLabDeliveryHost(client)
    settled = settle_step_effect(
        inputs=tracker,
        code_host=host,
        ledger=ledger,
        intent=intent,
        number=7,
        input_type="issue",
    )
    assert settled == "receipt"
    assert len(client.puts) == 1
    settled_record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert settled_record is not None and settled_record.status == "receipt"


def test_cancellation_before_recovery_no_put(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """Settlement with a human note writes nothing."""
    client = _FakeGitLabClient()
    client.notes = [_human_note()]
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    client.mr["sha"] = head
    client.mr["head_pipeline"] = {"status": "running", "sha": head}
    ledger.open_attempt(ATTEMPT, effective_configuration={"workflow": WORKFLOW_ID})
    ledger.record_step_effect_intent(
        ATTEMPT,
        "auto-merge",
        1,
        0,
        rendered_payload=f"enable-auto-merge {ATTEMPT}: squash on #{IID}",
        expected_target=AutoMergeTarget(
            pull_number=IID,
            merge_method="squash",
            revision=head,
            head_branch=ATTEMPT_BRANCH,
        ).to_dict(),
    )
    intent = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert intent is not None
    tracker = FakeStepTracker(agent_id=AGENT_ID)
    host = _GitLabDeliveryHost(client)
    with pytest.raises(StepTrackerError) as excinfo:
        settle_step_effect(
            inputs=tracker,
            code_host=host,
            ledger=ledger,
            intent=intent,
            number=7,
            input_type="issue",
        )
    # The permanent refusal is contained as a counted recovery failure:
    # a non-transient StepTrackerError chained from the refusal, never a
    # not-performed settlement of the open Intent.
    assert isinstance(excinfo.value.__cause__, AutoMergeUnavailable)
    assert "disabled by someone else" in str(excinfo.value)
    assert not excinfo.value.transient
    assert excinfo.value.failure_class == "gitlab"
    assert client.puts == []
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None and record.status == "intent"


def test_restart_settlement_landed_write_once(
    tmp_path: Path, ledger: RunLedger
) -> None:
    client = _FakeGitLabClient()
    client.mr["merge_when_pipeline_succeeds"] = True
    client.mr["squash"] = True  # landed as squash, the method the intent recorded
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    client.mr["sha"] = head
    client.mr["head_pipeline"] = {"status": "running", "sha": head}
    ledger.open_attempt(ATTEMPT, effective_configuration={"workflow": WORKFLOW_ID})
    ledger.record_step_effect_intent(
        ATTEMPT,
        "auto-merge",
        1,
        0,
        rendered_payload=f"enable-auto-merge {ATTEMPT}: squash on #{IID}",
        expected_target=AutoMergeTarget(
            pull_number=IID,
            merge_method="squash",
            revision=head,
            head_branch=ATTEMPT_BRANCH,
        ).to_dict(),
    )
    intent = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert intent is not None
    tracker = FakeStepTracker(agent_id=AGENT_ID)
    host = _GitLabDeliveryHost(client)
    settled = settle_step_effect(
        inputs=tracker,
        code_host=host,
        ledger=ledger,
        intent=intent,
        number=7,
        input_type="issue",
    )
    assert settled == "receipt"
    assert client.puts == []
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None and record.status == "receipt"


def _marker() -> AttemptMarker:
    return AttemptMarker(
        attempt=ATTEMPT,
        kind="enable-auto-merge",
        step="auto-merge",
        execution_number=1,
        ordinal=0,
    )


def _target(method: str) -> AutoMergeTarget:
    return AutoMergeTarget(
        pull_number=IID, merge_method=method, revision=HEAD, head_branch=ATTEMPT_BRANCH
    )


def _record_auto_merge_intent(ledger: RunLedger, method: str) -> Any:
    if not ledger.has_attempt(ATTEMPT):
        ledger.open_attempt(ATTEMPT, effective_configuration={"workflow": WORKFLOW_ID})
    ledger.record_step_effect_intent(
        ATTEMPT,
        "auto-merge",
        1,
        0,
        rendered_payload=f"enable-auto-merge {ATTEMPT}: {method} on #{IID}",
        expected_target=_target(method).to_dict(),
    )
    intent = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert intent is not None
    return intent


def test_settlement_opposite_enabled_gitlab_leaves_intent_open(
    ledger: RunLedger,
) -> None:
    """Settling sees enabled-to-the-other-method: unsettled, no receipt/PUT."""
    client = _FakeGitLabClient()
    client.mr["merge_when_pipeline_succeeds"] = True
    client.mr["squash"] = True  # enabled as squash; the intent asked merge
    intent = _record_auto_merge_intent(ledger, "merge")
    host = _GitLabDeliveryHost(client)
    with pytest.raises(StepTrackerError) as excinfo:
        settle_step_effect(
            inputs=FakeStepTracker(agent_id=AGENT_ID),
            code_host=host,
            ledger=ledger,
            intent=intent,
            number=7,
            input_type="issue",
        )
    assert not excinfo.value.ambiguous_write
    assert not excinfo.value.transient
    assert excinfo.value.failure_class == "gitlab"
    assert client.puts == []
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None and record.status == "intent"


def test_settlement_merged_opposite_method_receipts(ledger: RunLedger) -> None:
    """A merged MR settles as landed without asserting the method."""
    client = _FakeGitLabClient()
    client.mr["state"] = "merged"
    client.mr["squash"] = True  # merged by squash; the intent asked merge
    intent = _record_auto_merge_intent(ledger, "merge")
    host = _GitLabDeliveryHost(client)
    settled = settle_step_effect(
        inputs=FakeStepTracker(agent_id=AGENT_ID),
        code_host=host,
        ledger=ledger,
        intent=intent,
        number=7,
        input_type="issue",
    )
    assert settled == "receipt"
    assert client.puts == []
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None and record.status == "receipt"


def test_forward_already_enabled_opposite_unchanged(
    tmp_path: Path, ledger: RunLedger
) -> None:
    client = _FakeGitLabClient()
    client.mr["merge_when_pipeline_succeeds"] = True
    client.mr["squash"] = True  # enabled as squash; the step asks merge
    outcome, _head = _run(tmp_path, client, ledger, with_method="merge")
    assert outcome.result == "already-enabled"
    assert client.puts == []


def test_settling_perform_preread_opposite_raises_no_put() -> None:
    client = _FakeGitLabClient()
    client.mr["merge_when_pipeline_succeeds"] = True
    client.mr["squash"] = True
    host = _GitLabDeliveryHost(client)
    ctx = EffectContext(number=IID, input_type="issue", settling=True)
    with pytest.raises(StepTrackerError) as excinfo:
        AutoMergeEffect().perform(
            FakeStepTracker(agent_id=AGENT_ID), host, ctx, _target("merge"), "", _marker()
        )
    assert not excinfo.value.ambiguous_write
    assert excinfo.value.failure_class == "gitlab"
    assert client.puts == []


def test_settling_perform_adapter_opposite_raises_no_put() -> None:
    """The enable call reports already-enabled opposite after a clean pre-read."""

    class _ChangingHost(_GitLabDeliveryHost):
        def __init__(self, client: _FakeGitLabClient) -> None:
            super().__init__(client)
            self.fetch_calls = 0

        def fetch_auto_merge(self, number: int) -> Any:
            self.fetch_calls += 1
            if self.fetch_calls == 1:
                return None
            return super().fetch_auto_merge(number)

    client = _FakeGitLabClient()
    client.mr["merge_when_pipeline_succeeds"] = True
    client.mr["squash"] = True
    host = _ChangingHost(client)
    ctx = EffectContext(number=IID, input_type="issue", settling=True)
    with pytest.raises(StepTrackerError) as excinfo:
        AutoMergeEffect().perform(
            FakeStepTracker(agent_id=AGENT_ID), host, ctx, _target("merge"), "", _marker()
        )
    assert not excinfo.value.ambiguous_write
    assert client.puts == []


def test_nonsettling_find_opposite_enabled_unchanged() -> None:
    client = _FakeGitLabClient()
    client.mr["merge_when_pipeline_succeeds"] = True
    client.mr["squash"] = True
    host = _GitLabDeliveryHost(client)
    ctx = EffectContext(number=IID, input_type="issue")
    found = AutoMergeEffect().find(
        FakeStepTracker(agent_id=AGENT_ID), host, ctx, _target("merge"), _marker()
    )
    assert found is not None


def test_github_settling_find_opposite_enabled_unchanged() -> None:
    tracker = FakeStepTracker(agent_id=AGENT_ID)
    opened = tracker.open_pull_request(
        title="Add a greeting",
        head_branch=ATTEMPT_BRANCH,
        base_branch="main",
        body="Implements the greeting.",
        marker=AttemptMarker(
            attempt=ATTEMPT,
            kind="open-pull-request",
            step="open-pr",
            execution_number=1,
            ordinal=0,
        ),
    )
    tracker.auto_merge[opened.number] = AutoMergeState(
        enabled=True, merge_method="merge"
    )
    ctx = EffectContext(number=opened.number, input_type="issue", settling=True)
    target = AutoMergeTarget(
        pull_number=opened.number,
        merge_method="squash",
        revision=HEAD,
        head_branch=ATTEMPT_BRANCH,
    )
    found = AutoMergeEffect().find(tracker, tracker, ctx, target, _marker())
    assert found is not None


def test_ambiguous_forward_write_then_opposite_retry_find_leaves_intent_open(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """Sticky ambiguity (#1017): a landed opposite-method write never receipts."""
    client = _FakeGitLabClient()
    client.put_mode = "500_after_landed"
    client.on_put = lambda: client.mr.__setitem__("squash", True)
    outcome, _head = _run(tmp_path, client, ledger, with_method="merge")
    assert outcome.result == "error"
    assert len(client.puts) == 1
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None and record.status == "intent"


def _poll_workflow() -> Workflow:
    """The loop-test Workflow for the poll-handler recovery test."""
    return Workflow(
        id=WORKFLOW_ID,
        model="sonnet",
        input=InputDecl(type="issue", label="ready-for-agent"),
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
                agent=Agent(results={"done": {}}),
                max_executions=1,
                routes={"done": RouteTarget(end="completed")},
            )
        },
    )


def _never_run(claim: ConfirmedClaim) -> WorkflowResult:
    del claim
    raise AssertionError("recovery runs no Workflow step")


def test_poll_loop_contains_permanent_refusal_and_halts_after_three(
    ledger: RunLedger,
) -> None:
    """A permanent refusal in recovery is counted, retried, then halts (#1004).

    Drives the real settlement path through ``_poll_handle_unfinished_attempts``
    three times: the first two refusals retry (``CONTINUE``), the third
    records ``recovery-write-failure`` and returns 1. The Intent stays
    open throughout, with no PUT and no not-performed row.
    """
    client = _FakeGitLabClient()
    client.notes = [_human_note()]
    workflow = _poll_workflow()
    ledger.open_attempt(
        ATTEMPT,
        effective_configuration=full_effective_configuration(workflow),
    )
    ledger.set_attempt_state(ATTEMPT, "claim-confirmed")
    ledger.record_step_effect_intent(
        ATTEMPT,
        "auto-merge",
        1,
        0,
        rendered_payload=f"enable-auto-merge {ATTEMPT}: squash on #{IID}",
        expected_target=AutoMergeTarget(
            pull_number=IID,
            merge_method="squash",
            revision=HEAD,
            head_branch=ATTEMPT_BRANCH,
        ).to_dict(),
    )
    host = _GitLabDeliveryHost(client)
    loop_config = WorkerLoopConfig(
        claim_config=ClaimConfig(
            workflow_id=WORKFLOW_ID,
            input_type="issue",
            selection_label="ready-for-agent",
            base_branch="main",
            agent_login="agent-bot",
            agent_id=AGENT_ID,
            effective_configuration=full_effective_configuration(workflow),
        ),
        workflow=workflow,
        poll_interval_seconds=0.0,
    )
    state = _PollState(
        inputs=host,
        code_host=host,
        ledger=ledger,
        loop_config=loop_config,
        run_one_attempt=_never_run,
        sleep=lambda _seconds: None,
        max_sweeps=None,
        max_attempts=None,
        free_bytes=lambda _path: 10**18,
        minimum_free_bytes=0,
        halt_policy=HaltPolicy(),
        attempts_finished=0,
        sweeps=0,
        poll_interval=loop_config.poll_interval_seconds,
        commands_reconciled=True,
        ready_signaled=False,
        idle_announced=False,
        live_view=None,
    )

    def intent_open() -> None:
        record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
        assert record is not None and record.status == "intent"
        assert client.puts == []

    first = _poll_handle_unfinished_attempts(state)
    assert first is _PollSweepDecision.CONTINUE
    intent_open()
    second = _poll_handle_unfinished_attempts(state)
    assert second is _PollSweepDecision.CONTINUE
    intent_open()
    third = _poll_handle_unfinished_attempts(state)
    assert third == 1
    assert state.halt is not None
    assert state.halt.reason == "recovery-write-failure"
    intent_open()
    connection = sqlite3.connect(str(ledger.path))
    try:
        row = connection.execute(
            "SELECT reason FROM operator_halt WHERE id = 1"
        ).fetchone()
    finally:
        connection.close()
    assert row is not None and row[0] == "recovery-write-failure"
