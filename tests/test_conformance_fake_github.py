"""The fake GitHub API sidecar, without Docker (issue #816).

``conformance/fake_github.py`` is the Target Repository host the
verb-protocol harness points the containerised Worker at
(``target.api-url``): the GitHub REST subset the Worker and the Probe
touch — startup checks (``GET /user``, ``GET /repos/{o}/{r}``), queue
selection (the labeled open-issues sweep, the empty pulls list), the
Claim's reads and writes (assignment, Claim Comment, read-back, labeled
events, the base-branch tip) and the tracker states the suite drives
(``ok`` serves, ``unavailable`` fails every read). State lives in a JSON
file the harness edits between invocations; the server re-reads it per
request.

These tests drive the fake through the production code paths: the real
startup checks, the real step tracker and the real label authorisation —
so a fake that drifts from what the Worker needs fails here, not in CI.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

fake_github = __import__("sys").modules.get("script_fake_github")
if fake_github is None:
    from support.scripts import load_script

    fake_github = load_script("fake_github.py", ROOT / "conformance")

OWNER = "acme"
REPO = "widgets"
REPOSITORY = f"{OWNER}/{REPO}"
TOKEN = "github_pat_conformance_fake_000000000000000000000001"
AGENT_LOGIN = "conformance-agent"
AGENT_ID = 4242
LABEL = "agent:implement"


def _tracker(base_url: str) -> Any:
    from coding_agent.inputs.github import make_step_tracker

    return make_step_tracker(
        owner=OWNER,
        repo=REPO,
        token=TOKEN,
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
        base_url=base_url,
    )


def test_startup_checks_pass() -> None:
    """Identity resolves, the token has push permission and headroom."""
    from coding_agent.inputs.github import run_startup_checks

    path = fake_github.init_state_file(
        REPOSITORY, selection_label=LABEL, agent_login=AGENT_LOGIN, agent_id=AGENT_ID
    )
    with fake_github.serve(port=0, state_path=path) as server:
        result = run_startup_checks(TOKEN, OWNER, REPO, base_url=server.url)
    assert result.identity.login == AGENT_LOGIN
    assert result.identity.account_id == AGENT_ID
    assert result.push_allowed is True


def test_only_eligible_open_issues_are_selection_candidates(tmp_path: Path) -> None:
    """The labeled sweep lists eligible issues, never ineligible or closed ones."""
    del tmp_path
    path = fake_github.init_state_file(
        REPOSITORY, selection_label=LABEL, agent_login=AGENT_LOGIN, agent_id=AGENT_ID
    )
    fake_github.apply_set_issue(path, 301, True, LABEL, title="first")
    fake_github.apply_set_issue(path, 302, True, LABEL, title="second")
    fake_github.apply_set_issue(path, 303, False, LABEL, title="dropped")
    with fake_github.serve(port=0, state_path=path) as server:
        tracker = _tracker(server.url)
        listed = tracker.list_issue_candidates(LABEL)
        assert sorted(entry.number for entry in listed) == [301, 302]
        assert all(entry.input_type == "issue" for entry in listed)


def test_claim_receipts_round_trip() -> None:
    """Assign, claim, read back: the receipts the Claim settles on."""
    from coding_agent.inputs.authorisation import detect_identity_mode, label_authorised
    from coding_agent.inputs.marker import AttemptMarker

    path = fake_github.init_state_file(
        REPOSITORY, selection_label=LABEL, agent_login=AGENT_LOGIN, agent_id=AGENT_ID
    )
    fake_github.apply_set_issue(path, 311, True, LABEL, title="claim me")
    marker = AttemptMarker(
        attempt="implement#1/1", kind="claim", step="", execution_number=0, ordinal=1
    )
    with fake_github.serve(port=0, state_path=path) as server:
        tracker = _tracker(server.url)
        assert tracker.fetch_base_tip("main") == "b" * 40
        assert tracker.list_pull_request_candidates(LABEL) == []
        tracker.assign_input(311, "issue")
        readback = tracker.fetch_input(311, "issue")
        assert AGENT_LOGIN in readback.assignees
        event = tracker.read_labeled_event(311, "issue", LABEL)
        assert event is not None
        mode = detect_identity_mode(AGENT_ID, tracker.fetch_repository_owner_id())
        assert label_authorised(
            event, agent_login=AGENT_LOGIN, agent_id=AGENT_ID, identity_mode=mode
        )
        posted = tracker.post_claim_comment(311, "issue", f"claiming\n{tracker.format_marker(marker)}", marker)
        assert posted.marker_present is True
        found = tracker.find_comment_by_marker(311, "issue", marker)
        assert found is not None and found.comment_id == posted.comment_id
        assert found.author_login == AGENT_LOGIN


def test_unavailable_tracker_fails_selection() -> None:
    """``set-tracker unavailable`` fails the read the queue maps to ``tracker_unreachable``."""
    import time as _time

    from coding_agent.inputs.github import StepTrackerError
    from coding_agent.inputs.queue import tracker_error_reason

    path = fake_github.init_state_file(
        REPOSITORY, selection_label=LABEL, agent_login=AGENT_LOGIN, agent_id=AGENT_ID
    )
    fake_github.apply_set_issue(path, 321, True, LABEL, title="waiting")
    fake_github.apply_set_tracker(path, "unavailable", "tracker_unreachable")
    with fake_github.serve(port=0, state_path=path) as server:
        tracker = _tracker(server.url)
        started = _time.monotonic()
        try:
            tracker.list_issue_candidates(LABEL)
        except StepTrackerError as exc:
            assert tracker_error_reason(exc) == "tracker_unreachable"
        else:
            raise AssertionError("expected the unavailable tracker to fail")
        assert _time.monotonic() - started < 20.0
    fake_github.apply_set_tracker(path, "ok")
    with fake_github.serve(port=0, state_path=path) as server:
        assert [entry.number for entry in _tracker(server.url).list_issue_candidates(LABEL)] == [321]


def test_init_state_file_reports_the_fixture_tip(tmp_path: Path) -> None:
    """The harness stores the Git fixture's real ``HEAD`` so REST and Git agree."""
    real_tip = "e" * 40
    path = tmp_path / "fake-github.json"
    fake_github.init_state_file(
        REPOSITORY,
        selection_label=LABEL,
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
        path=path,
        base_tip=real_tip,
    )
    with fake_github.serve(port=0, state_path=path) as server:
        tracker = _tracker(server.url)
        assert tracker.fetch_base_tip("main") == real_tip


def test_default_state_keeps_the_placeholder_tip_without_a_fixture() -> None:
    """Without a fixture the fake keeps its long-standing placeholder tip."""
    state = fake_github.default_state(
        REPOSITORY,
        selection_label=LABEL,
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
    )
    assert state["base_tip"] == fake_github.BASE_TIP


def test_state_file_is_world_writable_for_cross_uid_sidecar(tmp_path: Path) -> None:
    """The bind-mounted state survives a host UID differing from the image agent UID."""
    import stat

    path = tmp_path / "fake-github.json"
    returned = fake_github.init_state_file(
        REPOSITORY, selection_label=LABEL, agent_login=AGENT_LOGIN, agent_id=AGENT_ID, path=path
    )
    assert returned == path
    assert stat.S_IMODE(path.stat().st_mode) == 0o666
    fake_github.apply_set_issue(path, 322, True, LABEL, title="cross-uid")
    assert stat.S_IMODE(path.stat().st_mode) == 0o666
    stored = fake_github.load_state(path)
    assert "322" in stored.get("issues", {})


def test_rate_limited_tracker_answers_rate_limit(tmp_path: Path) -> None:
    """``set-tracker unavailable/rate_limited`` reads as ``unavailable``/``rate_limited``."""
    import time as _time
    import urllib.request

    from coding_agent.inputs.errors import RateLimitExhausted
    from coding_agent.inputs.queue import tracker_error_reason

    path = fake_github.init_state_file(
        REPOSITORY, selection_label=LABEL, agent_login=AGENT_LOGIN, agent_id=AGENT_ID
    )
    fake_github.apply_set_issue(path, 323, True, LABEL, title="waiting")
    fake_github.apply_set_tracker(path, "unavailable", "rate_limited")
    with fake_github.serve(port=0, state_path=path) as server:
        import urllib.error as _urlerror

        try:
            with urllib.request.urlopen(
                f"{server.url}/repos/{OWNER}/{REPO}/issues?labels={LABEL}&state=open"
            ) as response:
                raise AssertionError(f"expected 403, got {response.status}")
        except _urlerror.HTTPError as exc:
            assert exc.code == 403
            assert exc.headers.get("x-ratelimit-remaining") == "0"
        started = _time.monotonic()
        try:
            _tracker(server.url).list_issue_candidates(LABEL)
        except RateLimitExhausted as exc:
            assert tracker_error_reason(exc) == "rate_limited"
            from coding_agent.operator.probe import (
                _tracker_error_reason as _probe_reason,
            )

            assert _probe_reason(exc) == "rate_limited"
        else:
            raise AssertionError("expected the rate-limited tracker to fail")
        assert _time.monotonic() - started < 20.0
    fake_github.apply_set_tracker(path, "ok")
    with fake_github.serve(port=0, state_path=path) as server:
        assert [entry.number for entry in _tracker(server.url).list_issue_candidates(LABEL)] == [323]


def test_rate_limited_tracker_keeps_startup_repository_read_whole() -> None:
    """The Worker restart stays whole while the queue reads rate-limited (#861).

    ``GET /repos/{owner}/{repo}`` is the startup push-permission and owner-id
    read: it must still answer 200 while the tracker is ``rate_limited`` so
    the stopped Worker restarts and serves ``identity``. The queue sweep
    (``issues?labels=``) must still answer the 403 rate-limit response the
    queue and the Probe map to ``unavailable``/``rate_limited``.
    """
    import urllib.request

    from coding_agent.inputs.github import run_startup_checks

    path = fake_github.init_state_file(
        REPOSITORY, selection_label=LABEL, agent_login=AGENT_LOGIN, agent_id=AGENT_ID
    )
    fake_github.apply_set_tracker(path, "unavailable", "rate_limited")
    with fake_github.serve(port=0, state_path=path) as server:
        result = run_startup_checks(TOKEN, OWNER, REPO, base_url=server.url)
        assert result.identity.login == AGENT_LOGIN
        assert result.push_allowed is True
        import urllib.error as _urlerror

        try:
            with urllib.request.urlopen(
                f"{server.url}/repos/{OWNER}/{REPO}/issues?labels={LABEL}&state=open"
            ) as response:
                raise AssertionError(f"expected 403, got {response.status}")
        except _urlerror.HTTPError as exc:
            assert exc.code == 403
            assert exc.headers.get("x-ratelimit-remaining") == "0"


def test_unavailable_tracker_keeps_startup_repository_read_whole() -> None:
    """The startup repository read stays whole for any simulated outage (#861)."""
    from coding_agent.inputs.github import run_startup_checks

    path = fake_github.init_state_file(
        REPOSITORY, selection_label=LABEL, agent_login=AGENT_LOGIN, agent_id=AGENT_ID
    )
    fake_github.apply_set_tracker(path, "unavailable", "tracker_unreachable")
    with fake_github.serve(port=0, state_path=path) as server:
        result = run_startup_checks(TOKEN, OWNER, REPO, base_url=server.url)
        assert result.identity.login == AGENT_LOGIN
        assert result.push_allowed is True
