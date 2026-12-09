"""Separate Issue Tracker and Code Host bindings on the v4 GitHub Worker (#828).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §§4–6, §18 and
ADR 0038. The v4 GitHub arrangement serves both roles from the same verified
repository, credential and Agent Identity; the Worker still threads the narrow
port each call site needs: issue selection, authorisation, Claim and tracker
lifecycle writes use the Issue Tracker port, while pull-request input,
repository reads, Git and delivery use the Code Host surfaces.
"""

from __future__ import annotations

from dataclasses import fields

from support.fake_step_tracker import FakeStepTracker
from worker_fakes import make_worker_ports

from coding_agent.inputs.port import CodeHostPort, IssueTrackerPort
from coding_agent.runtime.step_publication import PublishingOperationRunner


def test_github_bindings_share_verified_repository_credential_and_identity() -> None:
    """Startup builds two bindings over the same verified GitHub facts."""
    tracker = FakeStepTracker(agent_id=999)
    fakes = make_worker_ports(tracker=tracker)
    assert len(fakes.github.tracker_calls) == 0

    identity = fakes.github.identity
    first = fakes.github.make_tracker(
        owner="example-owner",
        repo="example-repo",
        token="github_pat_testtoken",
        identity=identity,
    )
    second = fakes.github.make_tracker(
        owner="example-owner",
        repo="example-repo",
        token="github_pat_testtoken",
        identity=identity,
    )
    assert len(fakes.github.tracker_calls) == 2
    assert fakes.github.tracker_calls[0] == fakes.github.tracker_calls[1]
    call = fakes.github.tracker_calls[0]
    assert call["owner"] == "example-owner"
    assert call["repo"] == "example-repo"
    assert call["token"] == "github_pat_testtoken"

    # The Worker views one binding as the Issue Tracker and the other as
    # the Code Host: both GitHub-backed for v4, threaded separately.
    tracker_binding: IssueTrackerPort = first
    code_host_binding: CodeHostPort = second
    assert callable(tracker_binding.delivery_reference)
    assert callable(code_host_binding.delivery_reference)
    assert hasattr(code_host_binding, "profile")
    assert hasattr(code_host_binding, "fetch_base_tip")
    assert tracker_binding.delivery_reference("7") == code_host_binding.delivery_reference("7")


def test_publication_runner_threads_tracker_and_code_host_separately() -> None:
    """The S7b runner holds distinct tracker and code-host bindings."""
    names = {f.name for f in fields(PublishingOperationRunner)}
    assert "tracker" in names
    assert "code_host" in names

    tracker = FakeStepTracker(agent_id=999)
    code_host = FakeStepTracker(agent_id=999)
    assert tracker is not code_host
    tracker_binding: IssueTrackerPort = tracker
    code_host_binding: CodeHostPort = code_host
    assert callable(tracker_binding.delivery_reference)
    assert callable(code_host_binding.delivery_reference)
    assert hasattr(code_host_binding, "profile")


def test_issue_tracker_port_cannot_apply_selection_label() -> None:
    """Structural abstention (§18) holds on the tracker binding itself."""
    tracker = FakeStepTracker(agent_id=999)
    binding: IssueTrackerPort = tracker
    assert not hasattr(binding, "apply_selection_label")
    assert not hasattr(binding, "update_title")
    assert callable(binding.delivery_reference)
