"""GitLab Claim authorisation, lifecycle and recovery through the ports (§5.1, §6).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §5.1 (the
GitLab dedicated-only rule on numeric ids: a verified ``User`` actor who
is not the Agent Identity; unknown actor types refused; no identity mode
detected and no YAML key selecting one), §5.2 (zero external writes at
selection for a removed label, an Agent addition, a bot actor, an
unverifiable actor, incomplete event history, an existing assignee and an
open blocker), §6.1–§6.2 (the lowest note id in force wins; the read-back
repeats label membership, authorisation and every guard and pins the
actor and time of the effective addition; a loser releases only its own
Claim), §6.3 (``n`` rebuilt from Attempt branches and GitLab notes after a
ledger loss), §14/§16 (an interrupt after an accepted Claim or finalisation
write, before its receipt, settles from the marker or current state and
repeats no write), §10.7/§14.4 (the one shape-based Quick Action detector:
composed notes escaped with the Attempt Marker byte-identical, a
post-comment document refused before its intent) and §15.3 (finalisation
applies the outcome labels, removes the Selection Label and posts one
terminal note, never closing or reopening the issue).

The seam is the real ``GitLabTracker`` over the stateful fake GitLab
client (``tests/support/fake_gitlab.py``) driven through
``sweep_and_claim`` / ``attempt_claim`` / ``perform_terminal_writes``.

Row ids: INP-1 … INP-6, INP-13, INP-19, INP-20, OP-14, REC-10, REC-22.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from support.fake_gitlab import (
    AGENT_ID,
    AGENT_LOGIN,
    BOT_ID,
    HUMAN_ID,
    HUMAN_LOGIN,
    FakeGitLabClient,
    make_gitlab_code_host,
    seeded_gitlab_client,
    user_payload,
)

from coding_agent.inputs.authorisation import gitlab_label_authorised, label_authorised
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
from coding_agent.inputs.errors import (
    CredentialFailure,
    PermissionRefusal,
    StepTrackerError,
)
from coding_agent.inputs.gitlab_tracker import (
    escape_gitlab_quick_actions,
    find_gitlab_quick_action,
)
from coding_agent.inputs.marker import AttemptMarker, format_attempt_marker
from coding_agent.inputs.port import InputComment, InputType, LabeledEvent, TrackedInput
from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.step_finalisation import (
    perform_terminal_writes,
    render_terminal_comment,
    terminal_writes_for_outcome,
)
from coding_agent.runtime.step_publication import PublicationContext, run_post_comment

LABEL = "agent:implement"
NUMBER = 30
HUMAN2_ID = 8
HUMAN2_LOGIN = "human-two"

T_ADD_BOT = "2026-09-01T00:00:00Z"
T_REMOVE = "2026-09-15T00:00:00Z"
T_ADD_HUMAN = "2026-10-01T00:00:00Z"
T_READD = "2026-10-05T00:00:00Z"


@dataclass
class _FakeCodeHost:
    base_tip: str = "t" * 40

    def fetch_base_tip(self, base_branch: str) -> str:
        _ = base_branch
        return self.base_tip

    def list_open_pull_requests(self) -> list[TrackedInput]:
        return []


def _event(
    event_id: int, action: str, user_id: int, username: str, created_at: str
) -> dict[str, Any]:
    return {
        "id": event_id,
        "action": action,
        "label": {"name": LABEL},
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
    client.label_events[NUMBER] = [
        _event(1, "add", BOT_ID, "some-bot", T_ADD_BOT),
        _event(2, "remove", HUMAN_ID, HUMAN_LOGIN, T_REMOVE),
        _event(3, "add", HUMAN_ID, HUMAN_LOGIN, T_ADD_HUMAN),
    ]
    client.calls.clear()
    return client


def _tracker(client: FakeGitLabClient) -> Any:
    from support.fake_gitlab import make_gitlab_tracker

    return make_gitlab_tracker(client)


def _config(tracker: Any, *, comments_declared: bool = False) -> ClaimConfig:
    effective: Mapping[str, object] = {"workflow": "implement"}
    return ClaimConfig(
        workflow_id="implement",
        input_type="issue",
        selection_label=LABEL,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration=effective,
        comments_declared=comments_declared,
    )


@pytest.fixture
def ledger(tmp_path: Path) -> RunLedger:
    return RunLedger(tmp_path / "ledger.db")


def _writes(client: FakeGitLabClient) -> list[str]:
    return [call for call in client.calls if not call.startswith("GET ")]


def _assignee_ids(client: FakeGitLabClient) -> list[int]:
    return [entry["id"] for entry in client.issues[NUMBER]["assignees"]]


def _wrap_after(tracker: Any, name: str, after: Callable[[Any], None]) -> None:
    """Run ``after`` once the wrapped tracker method has performed."""
    original = getattr(tracker, name)

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        after(result)
        return result

    setattr(tracker, name, wrapper)


def _interrupt_after(tracker: Any, name: str) -> Callable[[], None]:
    """Wrap ``name`` to raise after its write lands; return the restorer."""

    def boom(_result: Any) -> None:
        raise RuntimeError("interrupted after the write, before its receipt")

    original = getattr(tracker, name)

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        boom(result)
        return result

    setattr(tracker, name, wrapper)

    def restore() -> None:
        setattr(tracker, name, original)

    return restore


# --- §5.1 the dedicated-only rule on numeric ids ----------------------------


def _labeled_event(actor_id: int | None, actor_type: str) -> LabeledEvent:
    return LabeledEvent(
        label=LABEL,
        actor_login="someone",
        actor_id=actor_id,
        actor_type=actor_type,
        created_at=T_ADD_HUMAN,
    )


def test_gitlab_rule_requires_a_verified_user_who_is_not_the_agent() -> None:
    """§5.1: verified User only; the Agent, bots and unknown types refused."""
    assert gitlab_label_authorised(
        _labeled_event(HUMAN_ID, "User"), agent_id=AGENT_ID
    )
    assert not gitlab_label_authorised(
        _labeled_event(AGENT_ID, "User"), agent_id=AGENT_ID
    )
    assert not gitlab_label_authorised(
        _labeled_event(BOT_ID, "Bot"), agent_id=AGENT_ID
    )
    for unknown in ("Group", "SuperAdmin", "", "user"):
        assert not gitlab_label_authorised(
            _labeled_event(HUMAN_ID, unknown), agent_id=AGENT_ID
        ), unknown
    assert not gitlab_label_authorised(_labeled_event(None, "User"), agent_id=AGENT_ID)
    assert not gitlab_label_authorised(None, agent_id=AGENT_ID)


def test_github_and_jira_decisions_are_unchanged() -> None:
    """§5.1: the GitHub identity-mode rule keeps its decisions."""
    unknown = _labeled_event(HUMAN_ID, "Group")
    # GitHub shared identity still refuses only a Bot actor.
    assert label_authorised(
        unknown,
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
        identity_mode="shared-identity",
    )
    assert not label_authorised(
        _labeled_event(HUMAN_ID, "Bot"),
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
        identity_mode="shared-identity",
    )


# --- §5.2 zero external writes at selection ---------------------------------


def _refused_scenarios() -> dict[str, Callable[[FakeGitLabClient], None]]:
    def removed(client: FakeGitLabClient) -> None:
        client.label_events[NUMBER] = [
            _event(1, "add", HUMAN_ID, HUMAN_LOGIN, T_ADD_BOT),
            _event(2, "remove", HUMAN_ID, HUMAN_LOGIN, T_REMOVE),
        ]

    def agent_addition(client: FakeGitLabClient) -> None:
        client.label_events[NUMBER] = [
            _event(1, "add", AGENT_ID, AGENT_LOGIN, T_ADD_HUMAN)
        ]

    def bot_actor(client: FakeGitLabClient) -> None:
        client.label_events[NUMBER] = [
            _event(1, "add", BOT_ID, "some-bot", T_ADD_HUMAN)
        ]

    def unverifiable_actor(client: FakeGitLabClient) -> None:
        # No user record to verify the bot flag against (a 404 lookup).
        client.label_events[NUMBER] = [_event(1, "add", 9999, "ghost", T_ADD_HUMAN)]

    def unverifiable_bot_flag(client: FakeGitLabClient) -> None:
        # The lookup reports no ``bot`` field: no verified actor type.
        client.label_events[NUMBER] = [_event(1, "add", 555, "ghosty", T_ADD_HUMAN)]

    def existing_assignee(client: FakeGitLabClient) -> None:
        client.issues[NUMBER]["assignees"] = [
            {"id": HUMAN_ID, "username": HUMAN_LOGIN}
        ]

    def open_blocker(client: FakeGitLabClient) -> None:
        client.links[NUMBER] = [
            {
                "id": 84,
                "iid": 31,
                "issue_link_id": 1,
                "project_id": 77,
                "title": "Issues with auth",
                "state": "opened",
                "link_type": "is_blocked_by",
            }
        ]

    return {
        "removed-label": removed,
        "agent-addition": agent_addition,
        "bot-actor": bot_actor,
        "unverifiable-actor": unverifiable_actor,
        "unverifiable-bot-flag": unverifiable_bot_flag,
        "existing-assignee": existing_assignee,
        "open-blocker": open_blocker,
    }


@pytest.mark.parametrize("scenario", sorted(_refused_scenarios()))
def test_selection_refusals_write_nothing(
    scenario: str, ledger: RunLedger
) -> None:
    """§5.2: each refusal leaves the tracker untouched — zero writes."""
    client = _claimable_client()
    _refused_scenarios()[scenario](client)
    tracker = _tracker(client)
    assert (
        sweep_and_claim(tracker, _FakeCodeHost(), ledger, _config(tracker))  # type: ignore[arg-type]
        is None
    )
    assert _writes(client) == []
    assert client.notes[NUMBER] == []


def test_incomplete_event_history_writes_nothing_and_raises(
    ledger: RunLedger,
) -> None:
    """§5.1: a malformed label-history page fails closed, with zero writes."""
    client = _claimable_client()
    client.malformed_prefixes = {"/projects/77/issues/30/resource_label_events"}
    tracker = _tracker(client)
    with pytest.raises(StepTrackerError):
        sweep_and_claim(tracker, _FakeCodeHost(), ledger, _config(tracker))  # type: ignore[arg-type]
    assert _writes(client) == []


def test_gitlab_never_detects_an_identity_mode(ledger: RunLedger) -> None:
    """§5.1/§18: no repository-owner lookup is made for a GitLab tracker."""
    client = _claimable_client()
    tracker = _tracker(client)

    def owner_probe() -> int:
        raise AssertionError("identity mode must not be detected for GitLab")

    tracker.fetch_repository_owner_id = owner_probe
    claimed = sweep_and_claim(tracker, _FakeCodeHost(), ledger, _config(tracker))  # type: ignore[arg-type]
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.pin.identity_mode == "dedicated"


# --- §6.2 the Claim and its read-back ---------------------------------------


def test_claim_confirms_and_pins_the_effective_addition(ledger: RunLedger) -> None:
    """§6.2: assignment plus Claim note; the pin names actor, type and time."""
    client = _claimable_client()
    tracker = _tracker(client)
    claimed = sweep_and_claim(tracker, _FakeCodeHost(), ledger, _config(tracker))  # type: ignore[arg-type]
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.attempt_id == "implement#30/1"
    assert _assignee_ids(client) == [AGENT_ID]
    assert len(client.notes[NUMBER]) == 1
    assert format_attempt_marker(claim_marker_for("implement#30/1")) in (
        client.notes[NUMBER][0]["body"]
    )
    pin = claimed.pin
    assert pin.selection_actor_id == HUMAN_ID
    assert pin.selection_actor == HUMAN_LOGIN
    assert pin.selection_actor_type == "User"
    assert pin.selection_actor_at == T_ADD_HUMAN
    assert ledger.get_attempt("implement#30/1").state == "claim-confirmed"


def test_removal_between_the_reads_releases_the_claim(ledger: RunLedger) -> None:
    """§6.2: a removal after selection fails the read-back; own Claim released."""
    client = _claimable_client()
    tracker = _tracker(client)

    def remove_label(_result: Any) -> None:
        client.issues[NUMBER]["labels"] = []
        client.label_events[NUMBER].append(
            _event(4, "remove", HUMAN_ID, HUMAN_LOGIN, T_READD)
        )

    _wrap_after(tracker, "post_claim_comment", remove_label)
    claimed = attempt_claim(
        tracker, _FakeCodeHost(), ledger, _config(tracker),  # type: ignore[arg-type]
        tracker.fetch_input(NUMBER, "issue"), identity_mode="dedicated",
    )
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "selection-label"
    assert client.notes[NUMBER] == []
    assert _assignee_ids(client) == []
    assert ledger.get_attempt("implement#30/1").state == "released"


def test_human_readdition_after_removal_confirms_with_new_evidence(
    ledger: RunLedger,
) -> None:
    """§6.2: removal then a valid human re-addition pins the new actor/time."""
    client = _claimable_client()
    tracker = _tracker(client)

    def remove_then_readd(_result: Any) -> None:
        client.label_events[NUMBER].append(
            _event(4, "remove", HUMAN_ID, HUMAN_LOGIN, T_READD)
        )
        client.label_events[NUMBER].append(
            _event(5, "add", HUMAN2_ID, HUMAN2_LOGIN, "2026-10-06T00:00:00Z")
        )

    _wrap_after(tracker, "post_claim_comment", remove_then_readd)
    claimed = sweep_and_claim(tracker, _FakeCodeHost(), ledger, _config(tracker))  # type: ignore[arg-type]
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.pin.selection_actor_id == HUMAN2_ID
    assert claimed.pin.selection_actor_at == "2026-10-06T00:00:00Z"
    assert claimed.pin.selection_actor_type == "User"
    assert _assignee_ids(client) == [AGENT_ID]


def test_competing_claim_lowest_note_id_wins_and_loser_releases(
    ledger: RunLedger,
) -> None:
    """§6.1/§6.2: the lowest note id in force wins; the loser releases only its own."""
    client = _claimable_client()
    tracker = _tracker(client)
    competing_marker = format_attempt_marker(claim_marker_for("implement#30/1"))

    def insert_competing(result: Any) -> None:
        client.notes[NUMBER].append(
            {
                "id": result.comment_id - 1,
                "body": f"competing claim\n{competing_marker}",
                "author": {"id": AGENT_ID, "username": AGENT_LOGIN},
                "system": False,
                "created_at": "2026-10-02T00:00:00Z",
                "updated_at": "2026-10-02T00:00:00Z",
            }
        )

    _wrap_after(tracker, "post_claim_comment", insert_competing)
    claimed = attempt_claim(
        tracker, _FakeCodeHost(), ledger, _config(tracker),  # type: ignore[arg-type]
        tracker.fetch_input(NUMBER, "issue"), identity_mode="dedicated",
    )
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "claim-lost"
    # Only the loser's note is deleted; no terminal note is posted.
    remaining = client.notes[NUMBER]
    assert len(remaining) == 1
    assert remaining[0]["body"].startswith("competing claim")
    assert "kind=terminal" not in remaining[0]["body"]
    # The winner's ownership record stands: the shared assignment stays.
    assert _assignee_ids(client) == [AGENT_ID]
    # The ledger records the loser's Claim released; no Attempt is confirmed.
    assert ledger.get_attempt("implement#30/1").state == "released"
    assert ledger.get_outcome("implement#30/1") is None


def test_human_assignment_between_selection_and_readback_is_kept(
    ledger: RunLedger,
) -> None:
    """§6.2: a human assigned in between keeps it; the Claim is released."""
    client = _claimable_client()
    tracker = _tracker(client)

    def assign_human(_result: Any) -> None:
        client.issues[NUMBER]["assignees"].append(
            {"id": HUMAN_ID, "username": HUMAN_LOGIN}
        )

    _wrap_after(tracker, "post_claim_comment", assign_human)
    claimed = attempt_claim(
        tracker, _FakeCodeHost(), ledger, _config(tracker),  # type: ignore[arg-type]
        tracker.fetch_input(NUMBER, "issue"), identity_mode="dedicated",
    )
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "assigned"
    assert client.notes[NUMBER] == []
    assert _assignee_ids(client) == [HUMAN_ID]
    assert ledger.get_attempt("implement#30/1").state == "released"


# --- §7.4 input.comments on a GitLab-only project ----------------------------


def _note(
    note_id: int,
    body: str,
    author_id: int,
    username: str,
    created_at: str,
    *,
    system: bool = False,
) -> dict[str, Any]:
    return {
        "id": note_id,
        "body": body,
        "author": {"id": author_id, "username": username},
        "system": system,
        "created_at": created_at,
        "updated_at": created_at,
    }


def _publication_body() -> str:
    marker = format_attempt_marker(
        AttemptMarker(
            attempt="triage#7/1",
            kind="post-comment",
            step="brief",
            execution_number=2,
            ordinal=0,
        )
    )
    return (
        "## Agent Brief\n\nDo the thing.\n\n"
        "---\nAttempt: triage#7/1\nWorkflow: triage\nStep: brief\n\n"
        f"{marker}\n"
    )


def test_gitlab_claim_with_comments_declared_pins_only_trusted_notes(
    ledger: RunLedger,
) -> None:
    """§7.4: no repository owner, so only the issue author and the Agent
    Identity's publication are trusted; the Claim note, a stranger and a
    system note are left out, oldest first."""
    client = _claimable_client()
    # The Worker's own Claim note is posted during the Claim itself and
    # is among the notes read back at pinning; it must be left out too.
    client.notes[NUMBER] = [
        _note(600, "First answer.", HUMAN_ID, HUMAN_LOGIN, "2026-10-01T00:01:00Z"),
        _note(601, "Second answer.", HUMAN_ID, HUMAN_LOGIN, "2026-10-01T00:02:00Z"),
        _note(602, "Stranger note.", HUMAN2_ID, HUMAN2_LOGIN, "2026-10-01T00:03:00Z"),
        _note(604, _publication_body(), AGENT_ID, AGENT_LOGIN, "2026-10-01T00:05:00Z"),
        _note(
            605,
            "system note",
            HUMAN_ID,
            HUMAN_LOGIN,
            "2026-10-01T00:06:00Z",
            system=True,
        ),
    ]
    tracker = _tracker(client)
    claimed = sweep_and_claim(
        tracker,
        _FakeCodeHost(),  # type: ignore[arg-type]
        ledger,
        _config(tracker, comments_declared=True),
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert [comment.comment_id for comment in claimed.pinned_comments] == [
        600,
        601,
        604,
    ]
    assert [comment.role for comment in claimed.pinned_comments] == [
        "issue-author",
        "issue-author",
        "worker-publication",
    ]
    assert claimed.pinned_comments[-1].body == "## Agent Brief\n\nDo the thing."
    stored_set = ledger.get_pinned_comment_set(claimed.attempt_id)
    assert stored_set is not None
    assert stored_set.comment_count == 3
    assert stored_set.issue_author_id == HUMAN_ID
    assert stored_set.owner_id is None
    assert stored_set.agent_id == AGENT_ID


def test_gitlab_claim_leaves_out_same_username_different_id(
    ledger: RunLedger,
) -> None:
    """§7.4: trust is by numeric id; a stranger reusing the author's
    username is not trusted."""
    client = _claimable_client()
    client.notes[NUMBER] = [
        _note(610, "Impostor note.", 9999, HUMAN_LOGIN, "2026-10-01T00:01:00Z"),
        _note(611, "Author note.", HUMAN_ID, HUMAN_LOGIN, "2026-10-01T00:02:00Z"),
    ]
    tracker = _tracker(client)
    claimed = sweep_and_claim(
        tracker,
        _FakeCodeHost(),  # type: ignore[arg-type]
        ledger,
        _config(tracker, comments_declared=True),
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert [comment.comment_id for comment in claimed.pinned_comments] == [611]


def test_gitlab_claim_with_comments_declared_and_no_notes_pins_empty_set(
    ledger: RunLedger,
) -> None:
    """§7.4: an issue without notes confirms with an empty pinned set."""
    client = _claimable_client()
    tracker = _tracker(client)
    claimed = sweep_and_claim(
        tracker,
        _FakeCodeHost(),  # type: ignore[arg-type]
        ledger,
        _config(tracker, comments_declared=True),
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.pinned_comments == ()
    stored_set = ledger.get_pinned_comment_set(claimed.attempt_id)
    assert stored_set is not None
    assert stored_set.comment_count == 0
    assert stored_set.owner_id is None


def test_gitlab_unreadable_notes_during_pinning_release_the_claim(
    ledger: RunLedger,
) -> None:
    """§7.4: a failed notes read while pinning releases the Claim as
    ``comments-unreadable``."""
    client = _claimable_client()
    client.notes[NUMBER] = [
        _note(620, "Author note.", HUMAN_ID, HUMAN_LOGIN, "2026-10-01T00:01:00Z"),
    ]
    tracker = _tracker(client)
    armed = {"value": False}
    original_list_comments = tracker.list_comments

    def flaky_list_comments(number: int, input_type: Any) -> Any:
        if armed["value"]:
            armed["value"] = False
            raise RuntimeError("notes unreadable")
        return original_list_comments(number, input_type)

    tracker.list_comments = flaky_list_comments

    def arm(_result: Any) -> None:
        armed["value"] = True

    # The Base Tip is fetched immediately before the comments are
    # pinned, after the read-back revalidation that also lists notes.
    code_host: Any = _FakeCodeHost()
    _wrap_after(code_host, "fetch_base_tip", arm)
    claimed = attempt_claim(
        tracker,
        code_host,
        ledger,
        _config(tracker, comments_declared=True),
        tracker.fetch_input(NUMBER, "issue"),
        identity_mode="dedicated",
    )
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "comments-unreadable"
    assert ledger.get_pinned_comment_set("implement#30/1") is None


# --- §6.3 numbering after a ledger loss --------------------------------------


def test_next_attempt_number_after_ledger_loss_uses_branches_and_notes(
    ledger: RunLedger,
) -> None:
    """§6.3/§16.5: ``n`` comes from Attempt branches and the GitLab notes."""
    client = _claimable_client()
    tracker = _tracker(client)
    terminal = format_attempt_marker(terminal_marker_for("implement#30/3"))
    later = format_attempt_marker(
        AttemptMarker(
            attempt="implement#30/2", kind="post-comment", step="note",
            execution_number=1, ordinal=0,
        )
    )
    client.notes[NUMBER] = [
        {
            "id": 601,
            "body": f"earlier terminal\n{terminal}",
            "author": {"id": AGENT_ID, "username": AGENT_LOGIN},
            "system": False,
            "created_at": "2026-09-20T00:00:00Z",
            "updated_at": "2026-09-20T00:00:00Z",
        },
        {
            "id": 602,
            "body": f"earlier note\n{later}",
            "author": {"id": AGENT_ID, "username": AGENT_LOGIN},
            "system": False,
            "created_at": "2026-09-21T00:00:00Z",
            "updated_at": "2026-09-21T00:00:00Z",
        },
    ]
    claimed = sweep_and_claim(
        tracker,
        _FakeCodeHost(),  # type: ignore[arg-type]
        ledger,
        _config(tracker),
        known_branches=["agent/implement/30/4-a-lost-attempt"],
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.attempt_id == "implement#30/5"
    assert claimed.n == 5


# --- Quick Actions (§10.7, §14.4) -------------------------------------------


def test_quick_action_detector_is_by_shape() -> None:
    """#876 shape: any slash-command line counts; fences and prose do not."""
    assert find_gitlab_quick_action("/close") == "/close"
    assert find_gitlab_quick_action("/merge when ready") == "/merge when ready"
    assert find_gitlab_quick_action("  /unlabel ~bug") == "/unlabel ~bug"
    assert find_gitlab_quick_action("/someFutureCommand x") is not None
    assert find_gitlab_quick_action("text\nplease /close it") is None
    assert find_gitlab_quick_action("```\n/close\n```") is None
    assert find_gitlab_quick_action("no actions here") is None


@pytest.mark.parametrize(
    "document",
    [
        # A ```python line inside a ```md fence is not the closing fence
        # (it carries an info string), so /close after the real close runs.
        "```md\n```python\nx\n```\n\n/close",
        # Tildes inside a backtick fence do not toggle it.
        "```\n~~~\n```\n/close",
        # Four backticks open; three do not close a four-backtick fence.
        "````\n```\n````\n/close",
        # Three backticks with a backtick later in the line are not a fence.
        "```code``` inline\n/close",
        # An indented fence is plain text, never a certain fence.
        "    ```\n\n/close",
        # A fence opening on a list item's line is plain text.
        "- ```\n  x\n  ```\n\n/close",
        # A fence that is never closed is plain text and so are its lines.
        "```\n/close",
        # Lines after a never-closed opening stay plain even inside a
        # later closed fence: only a certain fence hides a Quick Action.
        "~~~\n```\n/close\n```",
        # A closing fence indented by one, two or three spaces still
        # closes (CommonMark section 4.5), so /close after it is plain (#927).
        "```\nx\n ```\n/close\n```\ny\n```",
        "```\nx\n  ```\n/close\n```\ny\n```",
        "```\nx\n   ```\n/close\n```\ny\n```",
        # The same with tildes.
        "~~~\nx\n  ~~~\n/close\n~~~\ny\n~~~",
        # An opening fence indented by one to three spaces ends the scan:
        # it and every line after it are plain text (#927).
        "  ```\nx\n```\n/close\n```",
        "  ```\n```\n/close\n  ```",
        # U+2028 and form feed are not Markdown line endings, so the
        # backticks after them are not at the start of a line (#927).
        "a\u2028```\n/close\n```",
        "a\f```\n/close\n```",
    ],
)
def test_quick_action_after_unusual_fence_is_found_and_escaped(document: str) -> None:
    """Only a certain (closed) fence hides a Quick Action (#914, #927)."""
    assert find_gitlab_quick_action(document) == "/close"
    escaped = escape_gitlab_quick_actions(document)
    assert "\\/close" in escaped
    assert find_gitlab_quick_action(escaped) is None


@pytest.mark.parametrize(
    "document",
    [
        "```\n/close\n```",
        "```python\n/close\n```",
        "~~~\n/close\n~~~",
        "~~~python\n/close\n~~~",
        # A closing fence indented by up to three spaces closes (#927).
        "```\n/close\n  ```",
        # Four spaces do not close a fence: /close stays inside it (#927).
        "```\n    ```\n/close\n```",
    ],
)
def test_quick_action_inside_closed_fence_is_not_found_or_escaped(
    document: str,
) -> None:
    """A closed backtick or tilde fence hides a Quick Action (#914, #927)."""
    assert find_gitlab_quick_action(document) is None
    assert escape_gitlab_quick_actions(document) == document


def test_quick_action_inside_crlf_fence_is_not_found_or_escaped() -> None:
    """CRLF is a line ending, so a CRLF fence hides /close (#927).

    Escaping still joins lines with ``\\n``, so the CRLF document comes
    back with LF endings and the /close line itself unchanged.
    """
    document = "```\r\n/close\r\n```"
    assert find_gitlab_quick_action(document) is None
    assert escape_gitlab_quick_actions(document) == "```\n/close\n```"


def test_escape_neutralises_actions_and_keeps_the_marker_byte_identical() -> None:
    """Composed-note escaping: the slash is escaped, the marker untouched."""
    marker_text = format_attempt_marker(claim_marker_for("implement#30/1"))
    body = f"/close\nmentioned /close inline\n```\n/merge\n```\n{marker_text}\n"
    escaped = escape_gitlab_quick_actions(body)
    assert find_gitlab_quick_action(escaped) is None
    assert "\\/close" in escaped
    assert "mentioned /close inline" in escaped
    assert "```\n/merge\n```" in escaped
    assert marker_text in escaped
    # A posted Claim note is escaped at the tracker and findable by marker.
    client = _claimable_client()
    tracker = _tracker(client)
    posted = tracker.post_claim_comment(
        NUMBER, "issue", f"/close\n{marker_text}\n", claim_marker_for("implement#30/1")
    )
    assert "\\/close" in client.notes[NUMBER][-1]["body"]
    found = tracker.find_comment_by_marker(
        NUMBER, "issue", claim_marker_for("implement#30/1")
    )
    assert found is not None and found.comment_id == posted.comment_id


def _seed_document(ledger: RunLedger, attempt_id: str, text: str) -> str:
    if not ledger.has_attempt(attempt_id):
        ledger.open_attempt(
            attempt_id, effective_configuration={"workflow": "implement"}
        )
    ledger.open_step_execution(attempt_id, "process", 1)
    ledger.end_step_execution(
        attempt_id, "process", 1, result="done", payload={"document": text}
    )
    return "process.done.document"


def test_post_comment_document_with_quick_action_refused_before_intent(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """§10.7: refused as ``error``; no Effect Intent and no note are recorded."""
    client = _claimable_client()
    tracker = _tracker(client)
    code_host = make_gitlab_code_host(client)
    attempt_id = "implement#30/1"
    _seed_document(ledger, attempt_id, "Blocked.\n/close")
    outcome = run_post_comment(
        context=PublicationContext(
            attempt_id=attempt_id,
            workflow_id="implement",
            input_number=NUMBER,
            config_digest="cfg-digest-1",
            inputs=tracker,
            code_host=code_host,
            with_body="process.done.document",
            ledger=ledger,
            step_id="explain",
            seq=1,
            input_type="issue",
        ),
        workspace=tmp_path,
    )
    assert outcome.result == "error"
    assert "Quick Action" in outcome.detail
    assert ledger.get_step_effect(attempt_id, "explain", 1, 0) is None
    assert client.notes[NUMBER] == []


# --- finalisation (§15.3) -----------------------------------------------------


def _terminal_body(tracker: Any, attempt_id: str, detail: str = "") -> str:
    return render_terminal_comment(
        attempt_id=attempt_id,
        outcome="completed",
        marker_text=tracker.format_marker(terminal_marker_for(attempt_id)),
        detail=detail,
    )


def _confirm_claim(ledger: RunLedger) -> tuple[FakeGitLabClient, Any, ConfirmedClaim]:
    client = _claimable_client()
    tracker = _tracker(client)
    claimed = sweep_and_claim(tracker, _FakeCodeHost(), ledger, _config(tracker))  # type: ignore[arg-type]
    assert isinstance(claimed, ConfirmedClaim)
    return client, tracker, claimed


def test_finalisation_labels_terminal_note_and_never_closes(
    ledger: RunLedger,
) -> None:
    """§15.3: end labels applied, Selection Label removed, one terminal note."""
    client, tracker, claimed = _confirm_claim(ledger)
    body = _terminal_body(tracker, claimed.attempt_id, detail="/close the request")
    perform_terminal_writes(
        inputs=tracker,
        code_host=_FakeCodeHost(),  # type: ignore[arg-type]
        ledger=ledger,
        attempt_id=claimed.attempt_id,
        number=NUMBER,
        input_type="issue",
        selection_label=LABEL,
        end_labels=("agent:done",),
        comment_body=body,
        writes=terminal_writes_for_outcome(),
    )
    issue = client.issues[NUMBER]
    assert LABEL not in issue["labels"]
    assert "agent:done" in issue["labels"]
    assert issue["state"] == "opened"
    assert _assignee_ids(client) == []
    terminal_notes = [
        note for note in client.notes[NUMBER] if "kind=terminal" in note["body"]
    ]
    assert len(terminal_notes) == 1
    # The composed detail line is escaped; the marker stays byte-identical.
    assert "\\/close the request" in terminal_notes[0]["body"]
    assert tracker.format_marker(terminal_marker_for(claimed.attempt_id)) in (
        terminal_notes[0]["body"]
    )


# --- interruption and restart (§14.2, §16.2) -----------------------------------


def test_interrupt_after_assignment_write_recovery_releases(
    ledger: RunLedger,
) -> None:
    """§16.2: interrupted after the assignment lands; restart releases it."""
    client = _claimable_client()
    tracker = _tracker(client)
    candidate = tracker.fetch_input(NUMBER, "issue")
    restore = _interrupt_after(tracker, "assign_input")
    with pytest.raises(RuntimeError):
        attempt_claim(
            tracker,
            _FakeCodeHost(),  # type: ignore[arg-type]
            ledger,
            _config(tracker),
            candidate,
            identity_mode="dedicated",
        )
    restore()
    assert _assignee_ids(client) == [AGENT_ID]
    assert client.notes[NUMBER] == []
    recover_unconfirmed_claim(tracker, ledger, "implement#30/1", NUMBER, "issue")
    assert _assignee_ids(client) == []
    assert client.notes[NUMBER] == []
    assert ledger.get_attempt("implement#30/1").state == "released"


def test_interrupt_after_claim_note_write_recovery_releases(
    ledger: RunLedger,
) -> None:
    """§16.2: interrupted after the Claim note lands; restart deletes and releases."""
    client = _claimable_client()
    tracker = _tracker(client)
    candidate = tracker.fetch_input(NUMBER, "issue")
    restore = _interrupt_after(tracker, "post_claim_comment")
    with pytest.raises(RuntimeError):
        attempt_claim(
            tracker,
            _FakeCodeHost(),  # type: ignore[arg-type]
            ledger,
            _config(tracker),
            candidate,
            identity_mode="dedicated",
        )
    restore()
    assert len(client.notes[NUMBER]) == 1
    recover_unconfirmed_claim(tracker, ledger, "implement#30/1", NUMBER, "issue")
    assert client.notes[NUMBER] == []
    assert _assignee_ids(client) == []
    assert ledger.get_attempt("implement#30/1").state == "released"


@pytest.mark.parametrize(
    "write_name",
    ["post_comment", "remove_label", "add_labels", "unassign_input"],
)
def test_interrupt_after_each_finalisation_write_repeats_nothing(
    write_name: str, ledger: RunLedger
) -> None:
    """§14.2/§15.2: restart settles each landed write and repeats no write."""
    client, tracker, claimed = _confirm_claim(ledger)
    code_host: Any = _FakeCodeHost()
    kwargs: dict[str, Any] = {
        "inputs": tracker,
        "code_host": code_host,
        "ledger": ledger,
        "attempt_id": claimed.attempt_id,
        "number": NUMBER,
        "input_type": "issue",
        "selection_label": LABEL,
        "end_labels": ("agent:done",),
        "comment_body": _terminal_body(tracker, claimed.attempt_id),
        "writes": terminal_writes_for_outcome(),
    }
    restore = _interrupt_after(tracker, write_name)
    with pytest.raises(RuntimeError):
        perform_terminal_writes(**kwargs)
    restore()
    perform_terminal_writes(**kwargs)

    terminal_notes = [
        note for note in client.notes[NUMBER] if "kind=terminal" in note["body"]
    ]
    assert len(terminal_notes) == 1
    issue = client.issues[NUMBER]
    assert issue["state"] == "opened"
    assert LABEL not in issue["labels"]
    assert "agent:done" in issue["labels"]
    assert _assignee_ids(client) == []
    posts = [call for call in client.calls if call.startswith("POST ")]
    puts = [call for call in client.calls if call.startswith("PUT ")]
    # One Claim note + one terminal note; no write is repeated on restart.
    # PUTs: assign, remove-label, add-labels, unassign.
    assert len(posts) == 2
    assert len(puts) == 4


# --- §5.1/§6.2 merge-request Selection Label authorisation (#944) -----------
#
# The fake/code host has no full merge-request Claim surface (its
# post_claim_comment returns a bare note id and its notes carry no author
# id), so the double below supplies only the in-memory Claim-port pieces
# (assignment, Claim comments) around the *real* GitLabCodeHost label-event
# reads. These cases prove the selection guard and the read-back release;
# they are not a claim that a full MR ConfirmedClaim works through the host.

MR_NUMBER = 31


@dataclass
class _GitLabMRClaimDouble:
    """Claim-port double delegating label reads to the real GitLab host."""

    client: FakeGitLabClient
    host: Any
    comments: list[InputComment] = field(default_factory=list)
    deleted: list[int] = field(default_factory=list)
    writes: list[str] = field(default_factory=list)
    label_error: Exception | None = None
    after_post: Callable[[], None] | None = None
    _next_comment_id: int = 900

    is_gitlab_tracker: bool = True
    agent_id: int = AGENT_ID
    agent_login: str = AGENT_LOGIN

    @property
    def target_repo(self) -> str:
        return str(self.host.target_repo)

    def format_marker(self, marker: AttemptMarker) -> str:
        return str(self.host.format_marker(marker))

    def fetch_input(self, number: int, input_type: InputType) -> TrackedInput:
        return _as_tracked(self.host.fetch_input(number, input_type))

    def list_pull_request_candidates(
        self, selection_label: str
    ) -> list[TrackedInput]:
        return [_as_tracked(c) for c in self.host.list_pull_request_candidates(selection_label)]

    def list_issue_candidates(self, selection_label: str) -> list[TrackedInput]:
        _ = selection_label
        return []

    def read_labeled_event(
        self, number: int, input_type: InputType, label: str
    ) -> LabeledEvent | None:
        if self.label_error is not None:
            raise self.label_error
        result: LabeledEvent | None = self.host.read_labeled_event(
            number, input_type, label
        )
        return result

    def has_open_blocker(
        self,
        number: int,
        input_type: InputType,
        *,
        description_blockers: bool | None = None,
    ) -> bool:
        _ = number, input_type, description_blockers
        return False

    def assign_input(self, number: int, input_type: InputType) -> None:
        _ = input_type
        self.writes.append("assign")
        self.client.merge_requests[number]["assignees"] = [
            {"id": AGENT_ID, "username": AGENT_LOGIN}
        ]

    def unassign_input(self, number: int, input_type: InputType) -> None:
        _ = input_type
        self.writes.append("unassign")
        self.client.merge_requests[number]["assignees"] = [
            entry
            for entry in self.client.merge_requests[number].get("assignees", [])
            if entry.get("id") != AGENT_ID
        ]

    def post_claim_comment(
        self,
        number: int,
        input_type: InputType,
        body: str,
        marker: AttemptMarker | None = None,
    ) -> InputComment:
        _ = number, input_type, marker
        self.writes.append("post_claim_comment")
        comment = InputComment(
            comment_id=self._next_comment_id,
            body=body,
            author_login=AGENT_LOGIN,
            author_id=AGENT_ID,
            created_at="2026-10-06T00:00:00Z",
        )
        self._next_comment_id += 1
        self.comments.append(comment)
        if self.after_post is not None:
            self.after_post()
        return comment

    def list_comments(
        self, number: int, input_type: InputType
    ) -> list[InputComment]:
        _ = number, input_type
        return list(self.comments)

    def delete_comment(self, comment_id: int) -> None:
        self.deleted.append(comment_id)
        self.comments = [c for c in self.comments if c.comment_id != comment_id]

    def find_comment_by_marker(
        self, number: int, input_type: InputType, marker: AttemptMarker
    ) -> InputComment | None:
        _ = number, input_type
        rendered = self.format_marker(marker)
        for comment in self.comments:
            if rendered in comment.body:
                return comment
        return None


def _as_tracked(value: Any) -> TrackedInput:
    assert isinstance(value, TrackedInput)
    return value


def _mr_claimable_client() -> FakeGitLabClient:
    client = seeded_gitlab_client()
    client.merge_requests[MR_NUMBER]["labels"] = [LABEL]
    client.merge_requests[MR_NUMBER]["assignees"] = []
    client.mr_label_events[MR_NUMBER] = [
        _event(1, "add", HUMAN_ID, HUMAN_LOGIN, T_ADD_HUMAN)
    ]
    client.calls.clear()
    return client


def _mr_double(client: FakeGitLabClient) -> Any:
    return _GitLabMRClaimDouble(client=client, host=make_gitlab_code_host(client))


def _mr_config(double: _GitLabMRClaimDouble) -> ClaimConfig:
    effective: Mapping[str, object] = {"workflow": "implement"}
    return ClaimConfig(
        workflow_id="implement",
        input_type="pull-request",
        selection_label=LABEL,
        base_branch="main",
        agent_login=double.agent_login,
        agent_id=double.agent_id,
        effective_configuration=effective,
    )


def _mr_assignee_ids(client: FakeGitLabClient) -> list[int]:
    return [entry["id"] for entry in client.merge_requests[MR_NUMBER]["assignees"]]


@pytest.mark.parametrize(
    "events",
    [
        [_event(1, "add", BOT_ID, "some-bot", T_ADD_BOT)],
        [_event(1, "add", AGENT_ID, AGENT_LOGIN, T_ADD_BOT)],
        [_event(1, "add", 555, "ghosty", T_ADD_BOT)],
        [
            _event(1, "add", HUMAN_ID, HUMAN_LOGIN, T_ADD_BOT),
            _event(2, "remove", HUMAN_ID, HUMAN_LOGIN, T_REMOVE),
        ],
    ],
    ids=["bot", "agent", "missing-bot-field", "removed"],
)
def test_gitlab_mr_selection_unauthorised_causes_zero_writes(
    ledger: RunLedger, events: list[dict[str, Any]]
) -> None:
    """§5.1/§5.2: an unauthorised MR Selection Label is never claimed."""
    client = _mr_claimable_client()
    client.mr_label_events[MR_NUMBER] = events
    double = _mr_double(client)
    claimed = sweep_and_claim(
        double, _FakeCodeHost(), ledger, _mr_config(double),  # type: ignore[arg-type]
    )
    assert claimed is None
    assert _writes(client) == []
    assert double.writes == []
    assert _mr_assignee_ids(client) == []


def test_gitlab_mr_selection_malformed_history_raises_with_zero_writes(
    ledger: RunLedger,
) -> None:
    """§5.1: a malformed MR history page at selection fails closed."""
    client = _mr_claimable_client()
    client.malformed_prefixes = {
        "/projects/77/merge_requests/31/resource_label_events"
    }
    double = _mr_double(client)
    with pytest.raises(StepTrackerError):
        sweep_and_claim(
            double, _FakeCodeHost(), ledger, _mr_config(double),  # type: ignore[arg-type]
        )
    assert _writes(client) == []
    assert double.writes == []


def test_gitlab_mr_readback_removal_releases_the_claim(ledger: RunLedger) -> None:
    """§6.2: authorisation lost after selection releases the Worker's Claim."""
    client = _mr_claimable_client()
    double = _mr_double(client)

    def remove_after_post() -> None:
        client.mr_label_events[MR_NUMBER].append(
            _event(2, "remove", HUMAN_ID, HUMAN_LOGIN, T_READD)
        )

    double.after_post = remove_after_post
    claimed = attempt_claim(
        double,
        _FakeCodeHost(),  # type: ignore[arg-type]
        ledger,
        _mr_config(double),
        double.fetch_input(MR_NUMBER, "pull-request"),
        identity_mode="dedicated",
    )
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "label-authorisation"
    assert double.deleted == [900]
    assert double.comments == []
    assert _mr_assignee_ids(client) == []
    assert ledger.get_attempt("implement#31/1").state == "released"


def test_gitlab_mr_readback_failed_lookup_releases_the_claim(
    ledger: RunLedger,
) -> None:
    """§6.2: a failed user lookup at read-back cannot establish authorisation."""
    client = _mr_claimable_client()
    double = _mr_double(client)

    def fail_lookup_after_post() -> None:
        client.forced[("GET", "/users/7")] = (500, {})

    double.after_post = fail_lookup_after_post
    claimed = attempt_claim(
        double,
        _FakeCodeHost(),  # type: ignore[arg-type]
        ledger,
        _mr_config(double),
        double.fetch_input(MR_NUMBER, "pull-request"),
        identity_mode="dedicated",
    )
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "label-authorisation"
    assert double.deleted == [900]
    assert double.comments == []
    assert _mr_assignee_ids(client) == []
    assert ledger.get_attempt("implement#31/1").state == "released"


def test_gitlab_mr_readback_release_keeps_assignment_when_other_claim_in_force(
    ledger: RunLedger,
) -> None:
    """§6.2: release removes the assignment only if no other Claim is in force."""
    client = _mr_claimable_client()
    double = _mr_double(client)
    other_body = format_attempt_marker(claim_marker_for("implement#31/1"))

    def remove_and_add_other_claim() -> None:
        client.mr_label_events[MR_NUMBER].append(
            _event(2, "remove", HUMAN_ID, HUMAN_LOGIN, T_READD)
        )
        double.comments.append(
            InputComment(
                comment_id=800,
                body=other_body,
                author_login=AGENT_LOGIN,
                author_id=AGENT_ID,
                created_at="2026-10-05T00:00:00Z",
            )
        )

    double.after_post = remove_and_add_other_claim
    claimed = attempt_claim(
        double,
        _FakeCodeHost(),  # type: ignore[arg-type]
        ledger,
        _mr_config(double),
        double.fetch_input(MR_NUMBER, "pull-request"),
        identity_mode="dedicated",
    )
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "label-authorisation"
    assert double.deleted == [900]
    assert [c.comment_id for c in double.comments] == [800]
    assert _mr_assignee_ids(client) == [AGENT_ID]


@pytest.mark.parametrize(
    "error",
    [
        CredentialFailure("GET", "/users/7"),
        PermissionRefusal("GET", "/users/7"),
    ],
    ids=["credential", "permission"],
)
def test_gitlab_mr_readback_credential_and_permission_errors_propagate(
    ledger: RunLedger, error: Exception
) -> None:
    """§6.2: halt-class read-back failures are never folded into a release."""
    client = _mr_claimable_client()
    double = _mr_double(client)
    double.label_error = error
    with pytest.raises(type(error)):
        attempt_claim(
            double,
            _FakeCodeHost(),  # type: ignore[arg-type]
            ledger,
            _mr_config(double),
            double.fetch_input(MR_NUMBER, "pull-request"),
            identity_mode="dedicated",
        )


def test_gitlab_mr_readback_unrelated_error_is_not_swallowed(
    ledger: RunLedger,
) -> None:
    """§6.2: only classified provider failures become a read-back release."""
    client = _mr_claimable_client()
    double = _mr_double(client)
    double.label_error = ValueError("boom")
    with pytest.raises(ValueError, match="boom"):
        attempt_claim(
            double,
            _FakeCodeHost(),  # type: ignore[arg-type]
            ledger,
            _mr_config(double),
            double.fetch_input(MR_NUMBER, "pull-request"),
            identity_mode="dedicated",
        )
