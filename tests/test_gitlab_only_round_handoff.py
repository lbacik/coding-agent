"""Round Handoff and inherited work on the GitLab-only pairing (#995).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §8 (the
versioned terminal record and pickup), §10.4/§10.5 (commit-and-push and
open-pull-request, including inherited work), §17 (the pickup counter)
and §2.11 (the GitLab-only arrangement). The seam is the real
``GitLabTracker``/``GitLabCodeHost`` over the stateful fake GitLab client
in ``tests/support/fake_gitlab.py``: the ``unfinished`` end publishes
through ``finish_attempt`` (which renders the v2 record through the
tracker's ``handoff_record_version`` before recording), the next Attempt
claims the offer through the shared pickup lane, and a clean
Continuation opens or finds its merge request from the inherited head.

Size note (#995): the complete encoded v2 bodies tested here run from a
few hundred characters to roughly 50k characters (a 7,990-character
four-byte-Unicode note plus its visible copy), at and beyond the
8,000-character note truncation. The real GitLab note-body size limit is
unverified (nowhere in the contract or this repository); the simulated
rejection below uses the fake client's ``max_note_body_chars`` knob.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from support.fake_gitlab import (
    AGENT_ID,
    AGENT_LOGIN,
    HUMAN_ID,
    HUMAN_LOGIN,
    FakeGitLabClient,
    make_gitlab_code_host,
    make_gitlab_tracker,
    seeded_gitlab_client,
)
from test_inherited_handoff_pr import ATTEMPT as CONTINUATION_ATTEMPT
from test_inherited_handoff_pr import (
    CLAIMED_REF,
    CONFIG_DIGEST,
    CONT_BRANCH,
    WORKFLOW_ID,
    _foreign_sha,
    _handed_off_tree,
    _push,
    _push_to_bare,
    _seed_document,
    _workspace_git,
)

from coding_agent.inputs.claim import (
    ClaimConfig,
    ConfirmedClaim,
    ReleasedClaim,
    claim_marker_for,
    sweep_and_claim,
    terminal_marker_for,
    winning_claim,
)
from coding_agent.inputs.errors import StepTrackerError
from coding_agent.inputs.gates import GateResult
from coding_agent.inputs.gitlab_tracker import escape_gitlab_quick_actions
from coding_agent.inputs.pickup import (
    PickupConfig,
    attempt_pickup_claim,
    newest_pickup_offer,
    pickup_exclusion_reason,
    sweep_pickup,
)
from coding_agent.inputs.port import InputComment, TrackedInput
from coding_agent.inputs.queue import EligibleInput, list_eligible_inputs
from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.round_handoff import (
    ROUND_HANDOFF_RECORD_VERSION_V2,
    RoundHandoffOffer,
    escape_reserved_fences_outside_v2_record,
    parse_handoff_block,
    render_handoff_section,
    truncate_note,
)
from coding_agent.runtime.step_finalisation import (
    FinalisationTarget,
    WorkflowEnded,
    _resolve_terminal_labels,
    finish_attempt,
    render_terminal_comment,
)
from coding_agent.runtime.step_operations import ValidationRegistry
from coding_agent.runtime.step_publication import (
    ClaimedRevision,
    PublicationContext,
    PullRequestBranches,
    run_open_pull_request,
)

WORKFLOW = "implement"
NUMBER = 30
SELECTION_LABEL = "agent:implement"
PICKUP_LABEL = "round-finished"
END_LABEL = "needs-followup"
SOURCE_ATTEMPT = "implement#30/1"
WORK = "a" * 40
BASE = "b" * 40
NASTY_NOTE = (
    "/close the issue\n"
    "/merge\n"
    "```\n/fenced stays fenced\n```\n"
    "-->\n-- >\n"
    "\\/already escaped\n"
    "<!-- round-handoff-record v1 fake\n"
    "<!-- round-handoff-record v2 fake\n"
    "héllo 🌍\r\nsecond line\n\n"
)


def _offer(**overrides: object) -> RoundHandoffOffer:
    fields: dict[str, object] = {
        "workflow_id": WORKFLOW,
        "issue": NUMBER,
        "attempt": SOURCE_ATTEMPT,
        "work_commit": WORK,
        "ref": "agent/implement-30-1-work",
        "base_revision": BASE,
        "note_kind": "hard",
        "note": NASTY_NOTE,
        "pickup_label": PICKUP_LABEL,
        "used": 1,
        "limit": 2,
        "selection_actor": HUMAN_LOGIN,
        "selection_actor_id": HUMAN_ID,
        "selection_actor_type": "User",
        "selection_actor_at": "2026-10-01T00:00:00Z",
    }
    fields.update(overrides)
    return RoundHandoffOffer(**fields)  # type: ignore[arg-type]


def _world(
    *, description_blockers: bool = False
) -> tuple[FakeGitLabClient, Any, Any]:
    """The seeded GitLab project with its real tracker and code host."""
    client = seeded_gitlab_client()
    tracker = make_gitlab_tracker(client, description_blockers=description_blockers)
    host = make_gitlab_code_host(client)
    return client, tracker, host


def _ledger(tmp_path: Path, name: str = "ledger") -> RunLedger:
    return RunLedger(tmp_path / f"{name}.db")


def _claim_config(tracker: Any) -> ClaimConfig:
    return ClaimConfig(
        workflow_id=WORKFLOW,
        input_type="issue",
        selection_label=SELECTION_LABEL,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration={"workflow": WORKFLOW},
    )


def _pickup_config(tracker: Any, **overrides: object) -> PickupConfig:
    fields: dict[str, object] = {
        "workflow_id": WORKFLOW,
        "pickup_label": PICKUP_LABEL,
        "limit": 2,
        "agent_login": tracker.agent_login,
        "agent_id": tracker.agent_id,
        "base_branch": "main",
        "effective_configuration": {"workflow": WORKFLOW},
        "verify_remote": lambda offer: True,
    }
    fields.update(overrides)
    return PickupConfig(**fields)  # type: ignore[arg-type]


def _terminal_body(tracker: Any, offer: RoundHandoffOffer | None, attempt: str) -> str:
    """The terminal body ``finish_attempt`` renders, v2-escaped (#995)."""
    section = (
        render_handoff_section(offer, tracker.handoff_record_version)
        if offer is not None
        else ""
    )
    body = render_terminal_comment(
        attempt_id=attempt,
        outcome="unfinished",
        marker_text=tracker.format_marker(terminal_marker_for(attempt)),
        ending_step="publish",
        step_result="pushed",
        workflow_end="unfinished",
        handoff_section=section,
    )
    if tracker.handoff_record_version == 2:
        body = escape_reserved_fences_outside_v2_record(body)
    return body


def _publish_offer(
    client: FakeGitLabClient,
    tracker: Any,
    host: Any,
    ledger: RunLedger,
    offer: RoundHandoffOffer,
) -> InputComment:
    """Publish ``offer`` by finishing its Attempt unfinished (#995, §8)."""
    ledger.open_attempt(offer.attempt, effective_configuration={"workflow": WORKFLOW})
    client.issues[NUMBER]["labels"] = [SELECTION_LABEL, "human-added"]
    finish_attempt(
        inputs=tracker,
        code_host=host,
        ledger=ledger,
        attempt_id=offer.attempt,
        target=FinalisationTarget(
            number=NUMBER, input_type="issue", selection_label=SELECTION_LABEL
        ),
        decision=WorkflowEnded(
            category="unfinished",
            reason="ended at end unfinished after result pushed of step publish",
            ending_step="publish",
            step_result="pushed",
            workflow_end="unfinished",
        ),
        end_labels_for={"unfinished": (END_LABEL,)},
        handoff=offer,
        uncommitted_count=0,
    )
    found = tracker.find_comment_by_marker(
        NUMBER, "issue", terminal_marker_for(offer.attempt)
    )
    assert found is not None
    return cast(InputComment, found)


def _candidate(tracker: Any) -> TrackedInput:
    candidate: TrackedInput = cast(TrackedInput, tracker.fetch_input(NUMBER, "issue"))
    return candidate


def _newest(tracker: Any) -> tuple[RoundHandoffOffer, InputComment] | None:
    return newest_pickup_offer(
        tracker.list_comments(NUMBER, "issue"),
        agent_id=AGENT_ID,
        workflow_id=WORKFLOW,
        issue_number=NUMBER,
        format_marker=tracker.format_marker,
    )


def _clear_assignees(client: FakeGitLabClient) -> None:
    client.issues[NUMBER]["assignees"] = []


# --- publishing: the v2 record, the labels, restart replay -------------------------


def test_finish_attempt_publishes_v2_offer_and_pickup_labels(
    tmp_path: Path,
) -> None:
    """An unfinished offer applies exactly the Pickup Label (§8, #995).

    The stored note carries one v2 record and no v1 fence, the nasty note
    survives GitLab's Quick-Action escaping byte-exact, the configured
    end label is replaced by the Pickup Label, a concurrently added
    human label survives the delta writes, and a restart replay of the
    recorded outcome repeats no external write.
    """
    client, tracker, host = _world()
    ledger = _ledger(tmp_path)
    offer = _offer()
    assert tracker.handoff_record_version == 2

    comment = _publish_offer(client, tracker, host, ledger, offer)

    stored = client.notes[NUMBER][-1]["body"]
    assert stored.count("<!-- round-handoff-record v2") == 1
    assert "<!-- round-handoff-record v1" not in stored
    assert "\\/close the issue" in stored
    assert parse_handoff_block(stored) == offer
    assert _newest(tracker) == (offer, comment)
    labels = client.issues[NUMBER]["labels"]
    assert SELECTION_LABEL not in labels
    assert END_LABEL not in labels
    assert PICKUP_LABEL in labels
    assert "human-added" in labels

    puts_before = [call for call in client.calls if call.startswith("PUT")]
    notes_before = len(client.notes[NUMBER])
    finish_attempt(
        inputs=tracker,
        code_host=host,
        ledger=ledger,
        attempt_id=SOURCE_ATTEMPT,
        target=FinalisationTarget(
            number=NUMBER, input_type="issue", selection_label=SELECTION_LABEL
        ),
        decision=WorkflowEnded(
            category="unfinished",
            reason="replayed",
            ending_step="publish",
            step_result="pushed",
            workflow_end="unfinished",
        ),
        end_labels_for={"unfinished": (END_LABEL,)},
        handoff=offer,
        uncommitted_count=0,
    )
    assert len(client.notes[NUMBER]) == notes_before
    assert [call for call in client.calls if call.startswith("PUT")] == puts_before
    assert client.issues[NUMBER]["labels"] == labels


def test_exhausted_offer_keeps_configured_end_labels(tmp_path: Path) -> None:
    """The last round ends with the configured labels, no pickup (§17)."""
    client, tracker, host = _world()
    ledger = _ledger(tmp_path)
    offer = _offer(used=2, exhausted=True, exhaustion_reason="pickup-limit-reached")

    body = _terminal_body(tracker, offer, SOURCE_ATTEMPT)
    _, end_labels, _ = _resolve_terminal_labels(
        None, "unfinished", body, SELECTION_LABEL, {"unfinished": (END_LABEL,)}
    )
    assert end_labels == (END_LABEL,)

    _publish_offer(client, tracker, host, ledger, offer)
    labels = client.issues[NUMBER]["labels"]
    assert END_LABEL in labels
    assert PICKUP_LABEL not in labels

    candidate = _candidate(tracker)
    listed = TrackedInput(
        number=NUMBER,
        input_type="issue",
        title=candidate.title,
        body=candidate.body,
        is_open=True,
        labels=(SELECTION_LABEL, PICKUP_LABEL),
        assignees=(),
        created_at=candidate.created_at,
        author_login=HUMAN_LOGIN,
        author_id=HUMAN_ID,
    )
    assert (
        pickup_exclusion_reason(
            listed,
            offer=offer,
            pickup_label=PICKUP_LABEL,
            blocker_open=False,
            claim_in_force=False,
        )
        == "pickup-exhausted"
    )
    assert (
        sweep_pickup(
            tracker,
            host,
            _ledger(tmp_path, "exhausted"),
            _claim_config(tracker),
            _pickup_config(tracker),
            identity_mode="dedicated",
        )
        is None
    )


# --- pickup: claim, counter, race ---------------------------------------------------


def test_pickup_claim_starts_from_recorded_revision_with_exact_note(
    tmp_path: Path,
) -> None:
    """The next Attempt pins the recorded revision and note (§8, #995)."""
    client, tracker, host = _world()
    ledger = _ledger(tmp_path)
    offer = _offer()
    source = _publish_offer(client, tracker, host, ledger, offer)
    _clear_assignees(client)

    claimed = attempt_pickup_claim(
        tracker,
        host,
        ledger,
        _claim_config(tracker),
        _pickup_config(tracker),
        _candidate(tracker),
        identity_mode="dedicated",
        offer=offer,
        source_comment=source,
    )

    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.attempt_id == "implement#30/2"
    assert claimed.pickup_offer == offer
    assert claimed.pin.base_revision == BASE
    assert claimed.pin.pickup_work_commit == WORK
    assert claimed.pin.pickup_ref == offer.ref
    assert claimed.pin.pickup_used == 1
    assert claimed.pin.pickup_limit == 2
    row = ledger.get_attempt_pin(claimed.attempt_id)
    assert row is not None
    assert row.base_revision == BASE
    assert row.pickup_used == 1

    # Exactly-once counting: the in-force Claim makes the next sweep a
    # no-op — no second Claim Comment, no second Continuation pin.
    notes_before = len(client.notes[NUMBER])
    assert (
        sweep_pickup(
            tracker,
            host,
            ledger,
            _claim_config(tracker),
            _pickup_config(tracker),
            identity_mode="dedicated",
        )
        is None
    )
    assert len(client.notes[NUMBER]) == notes_before


def test_two_workers_one_offer_settle_to_one_continuation(tmp_path: Path) -> None:
    """One Continuation: the lowest in-force Claim wins, loser cleans up.

    Worker A claims the offer. Worker B (a fresh ledger) posts its own
    Claim Comment in the both-posted interleaving: ``winning_claim``
    settles on A's lower comment id, B removes only its own comment with
    A's assignment untouched, and B's sweep writes nothing further.
    """
    client, tracker, host = _world()
    ledger_a = _ledger(tmp_path, "a")
    offer = _offer()
    source = _publish_offer(client, tracker, host, ledger_a, offer)
    _clear_assignees(client)
    claimed_a = attempt_pickup_claim(
        tracker,
        host,
        ledger_a,
        _claim_config(tracker),
        _pickup_config(tracker),
        _candidate(tracker),
        identity_mode="dedicated",
        offer=offer,
        source_comment=source,
    )
    assert isinstance(claimed_a, ConfirmedClaim)
    claim_a = tracker.find_comment_by_marker(
        NUMBER, "issue", claim_marker_for(claimed_a.attempt_id)
    )
    assert claim_a is not None

    ledger_b = _ledger(tmp_path, "b")
    claim_b = tracker.post_claim_comment(
        NUMBER,
        "issue",
        "coding-agent claims implement#30/3 for the claim.\n"
        + tracker.format_marker(claim_marker_for("implement#30/3")),
        claim_marker_for("implement#30/3"),
    )
    winner = winning_claim(
        tracker.list_comments(NUMBER, "issue"),
        ledger_b,
        AGENT_ID,
        tracker.format_marker,
    )
    assert winner is not None
    assert winner.comment_id == claim_a.comment_id

    tracker.delete_comment(NUMBER, "issue", claim_b.comment_id)
    remaining = tracker.list_comments(NUMBER, "issue")
    assert any(c.comment_id == claim_a.comment_id for c in remaining)
    assert all(c.comment_id != claim_b.comment_id for c in remaining)
    assert any(
        assignee["id"] == AGENT_ID for assignee in client.issues[NUMBER]["assignees"]
    )

    notes_before = len(client.notes[NUMBER])
    assert (
        sweep_pickup(
            tracker,
            host,
            ledger_b,
            _claim_config(tracker),
            _pickup_config(tracker),
            identity_mode="dedicated",
        )
        is None
    )
    assert len(client.notes[NUMBER]) == notes_before
    assert ledger_b.get_attempt_pin("implement#30/3") is None


def test_moved_ref_releases_claim_as_pickup_unavailable(tmp_path: Path) -> None:
    """A ref that moved away releases with no pin and no Claim left (§8)."""
    client, tracker, host = _world()
    ledger = _ledger(tmp_path)
    offer = _offer()
    source = _publish_offer(client, tracker, host, ledger, offer)
    _clear_assignees(client)

    refused = attempt_pickup_claim(
        tracker,
        host,
        ledger,
        _claim_config(tracker),
        _pickup_config(tracker, verify_remote=lambda offer: False),
        _candidate(tracker),
        identity_mode="dedicated",
        offer=offer,
        source_comment=source,
    )

    assert isinstance(refused, ReleasedClaim)
    assert refused.reason == "pickup-unavailable"
    assert ledger.get_attempt_pin("implement#30/2") is None
    assert (
        tracker.find_comment_by_marker(
            NUMBER, "issue", claim_marker_for("implement#30/2")
        )
        is None
    )


def test_description_blockers_hold_in_the_pickup_lane(tmp_path: Path) -> None:
    """``description-blockers`` blocks the pickup lane too (§5.3, #995)."""
    client, tracker, host = _world(description_blockers=True)
    blocker = dict(client.issues[NUMBER])
    blocker.update({"iid": 31, "id": 3031, "state": "opened", "description": "x"})
    client.issues[31] = blocker
    client.links[NUMBER] = []
    client.issues[NUMBER]["description"] = "Work.\n\nBlocked by: #31\n"
    offer = _offer()
    tracker.post_comment(
        NUMBER,
        "issue",
        _terminal_body(tracker, offer, SOURCE_ATTEMPT),
        terminal_marker_for(SOURCE_ATTEMPT),
    )
    client.issues[NUMBER]["labels"] = [PICKUP_LABEL]
    _clear_assignees(client)
    assert tracker.has_open_blocker(NUMBER, "issue") is True

    notes_before = len(client.notes[NUMBER])
    blocking_config = replace(_claim_config(tracker), description_blockers=True)
    assert (
        sweep_pickup(
            tracker,
            host,
            _ledger(tmp_path),
            blocking_config,
            _pickup_config(tracker),
            identity_mode="dedicated",
        )
        is None
    )
    assert len(client.notes[NUMBER]) == notes_before


# --- trust: forged, superseded, system, label-without-record -------------------------


def _append_note(
    client: FakeGitLabClient,
    body: str,
    *,
    note_id: int,
    author_id: int,
    system: bool = False,
) -> None:
    client.notes.setdefault(NUMBER, []).append(
        {
            "id": note_id,
            "body": body,
            "author": {
                "id": author_id,
                "username": AGENT_LOGIN if author_id == AGENT_ID else HUMAN_LOGIN,
            },
            "system": system,
            "created_at": "2026-10-03T00:00:00Z",
            "updated_at": "2026-10-03T00:00:00Z",
        }
    )


def test_forged_system_and_label_only_signals_claim_nothing(tmp_path: Path) -> None:
    """Foreign/system records and a bare Pickup Label write nothing (§8)."""
    client, tracker, host = _world()
    offer = _offer()
    body = _terminal_body(tracker, offer, SOURCE_ATTEMPT)
    _append_note(client, body, note_id=900, author_id=HUMAN_ID)
    _append_note(client, body, note_id=901, author_id=AGENT_ID, system=True)
    client.issues[NUMBER]["labels"] = [PICKUP_LABEL]
    _clear_assignees(client)

    listed = tracker.list_comments(NUMBER, "issue")
    # The system note never surfaces as a comment; the foreign note does
    # not trust (its author is not the Agent Identity's numeric id).
    assert all(comment.comment_id != 901 for comment in listed)
    assert _newest(tracker) is None
    assert (
        newest_pickup_offer(
            listed,
            agent_id=None,
            workflow_id=WORKFLOW,
            issue_number=NUMBER,
            format_marker=tracker.format_marker,
        )
        is None
    )

    notes_before = len(client.notes[NUMBER])
    calls_before = list(client.calls)
    assert (
        sweep_pickup(
            tracker,
            host,
            _ledger(tmp_path),
            _claim_config(tracker),
            _pickup_config(tracker),
            identity_mode="dedicated",
        )
        is None
    )
    assert len(client.notes[NUMBER]) == notes_before
    assert client.issues[NUMBER]["labels"] == [PICKUP_LABEL]
    assert not any(call.startswith("POST") for call in client.calls[len(calls_before) :])


def test_superseded_offer_claims_nothing(tmp_path: Path) -> None:
    """A newer trusted ordinary terminal replaces the offer (§8)."""
    client, tracker, host = _world()
    offer = _offer()
    tracker.post_comment(
        NUMBER,
        "issue",
        _terminal_body(tracker, offer, SOURCE_ATTEMPT),
        terminal_marker_for(SOURCE_ATTEMPT),
    )
    assert _newest(tracker) is not None
    tracker.post_comment(
        NUMBER,
        "issue",
        _terminal_body(tracker, None, "implement#30/2"),
        terminal_marker_for("implement#30/2"),
    )
    client.issues[NUMBER]["labels"] = [PICKUP_LABEL]
    _clear_assignees(client)
    assert _newest(tracker) is None

    notes_before = len(client.notes[NUMBER])
    assert (
        sweep_pickup(
            tracker,
            host,
            _ledger(tmp_path),
            _claim_config(tracker),
            _pickup_config(tracker),
            identity_mode="dedicated",
        )
        is None
    )
    assert len(client.notes[NUMBER]) == notes_before


def test_human_reset_after_exhaustion_claims_via_selection(tmp_path: Path) -> None:
    """Re-applying the Selection Label starts a fresh series (§17, #995)."""
    client, tracker, host = _world()
    offer = _offer(used=2, exhausted=True, exhaustion_reason="pickup-limit-reached")
    tracker.post_comment(
        NUMBER,
        "issue",
        _terminal_body(tracker, offer, SOURCE_ATTEMPT),
        terminal_marker_for(SOURCE_ATTEMPT),
    )
    client.issues[NUMBER]["labels"] = [SELECTION_LABEL, PICKUP_LABEL]
    _clear_assignees(client)

    claimed = sweep_and_claim(
        tracker,
        host,
        _ledger(tmp_path),
        _claim_config(tracker),
        pickup=_pickup_config(tracker),
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.pickup_offer is None
    assert claimed.pin.pickup_used is None


# --- queue listing ---------------------------------------------------------------------


def test_queue_listing_shows_the_waiting_offer(tmp_path: Path) -> None:
    """The queue lists the waiting offer on the pickup lane (#995, §5.2)."""
    client, tracker, host = _world()
    offer = _offer()
    tracker.post_comment(
        NUMBER,
        "issue",
        _terminal_body(tracker, offer, SOURCE_ATTEMPT),
        terminal_marker_for(SOURCE_ATTEMPT),
    )
    client.issues[NUMBER]["labels"] = [PICKUP_LABEL]
    _clear_assignees(client)

    enumeration = list_eligible_inputs(
        tracker,
        host,
        _ledger(tmp_path),
        _claim_config(tracker),
        pickup=_pickup_config(tracker),
        identity_mode="dedicated",
    )
    assert EligibleInput(number=NUMBER, kind="issue", lane="pickup") in enumeration.entries


# --- inherited work and the merge request ----------------------------------------------


def _open_mr(
    git: Any,
    client: FakeGitLabClient,
    tracker: Any,
    host: Any,
    ledger: RunLedger,
    base: str,
    work: str,
) -> Any:
    _seed_document(ledger, CONTINUATION_ATTEMPT, "Implements the recovery change.")
    client.branches[CLAIMED_REF] = work
    client.mr_sha = work

    def gate() -> GateResult:
        return GateResult(status="ok", reason="")

    return run_open_pull_request(
        context=PublicationContext(
            attempt_id=CONTINUATION_ATTEMPT,
            workflow_id=WORKFLOW_ID,
            input_number=NUMBER,
            config_digest=CONFIG_DIGEST,
            inputs=tracker,
            code_host=host,
            with_body="process.done.document",
            with_requires=(),
            validation_registry=ValidationRegistry(),
            gate=gate,
            ledger=ledger,
            step_id="open-pr",
            seq=1,
        ),
        git=git,
        issue_title="a title",
        branches=PullRequestBranches(
            attempt_branch=CONT_BRANCH, base_branch="main", base_revision=base
        ),
        claimed=ClaimedRevision(
            claimed_work_commit=work,
            claimed_ref=CLAIMED_REF,
            claimed_base_revision=base,
        ),
        draft=False,
    )


def _mr_posts(client: FakeGitLabClient) -> list[str]:
    return [
        call
        for call in client.calls
        if call.startswith("POST") and "merge_requests" in call
    ]


def test_clean_continuation_opens_and_finds_mr_from_inherited_head(
    tmp_path: Path,
) -> None:
    """Clean tree + inherited head: one MR, no extra commit (§10.4/§10.5)."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
    git = _workspace_git(repo, bare)
    client, tracker, host = _world()
    ledger = _ledger(tmp_path)

    pushed = _push(
        git,
        ledger,
        work,
        report_inherited_work=True,
        claimed_work_commit=work,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision=base,
    )
    assert pushed.result == "no-changes-with-handoff"
    assert pushed.revision == work
    assert git.head_sha() == work

    outcome = _open_mr(git, client, tracker, host, ledger, base, work)
    assert outcome.result == "opened"
    assert outcome.revision == work
    assert outcome.facts["branch"] == CLAIMED_REF
    assert outcome.facts["inherited"] is True
    assert outcome.facts["claimed_work_commit"] == work
    assert len(_mr_posts(client)) == 1
    mr = client.merge_requests[outcome.facts["pull_number"]]
    assert mr["source_branch"] == CLAIMED_REF
    assert mr["sha"] == work
    assert mr["state"] == "opened"

    # Restart replay of the same step finds the existing MR: no new POST.
    replay = _open_mr(git, client, tracker, host, ledger, base, work)
    assert replay.result == "already-open"
    assert replay.facts["pull_number"] == outcome.facts["pull_number"]
    assert len(_mr_posts(client)) == 1
    assert git.head_sha() == work


def test_moved_inherited_ref_is_unavailable_revision(tmp_path: Path) -> None:
    """A moved inherited ref reports ``unavailable-revision`` (§10.5)."""
    repo, bare = tmp_path / "repo", tmp_path / "remote.git"
    base, work = _handed_off_tree(repo, bare)
    foreign = _foreign_sha(repo, work)
    _push_to_bare(repo, bare, foreign, CLAIMED_REF)
    git = _workspace_git(repo, bare)
    client, tracker, host = _world()
    ledger = _ledger(tmp_path)

    pushed = _push(
        git,
        ledger,
        work,
        report_inherited_work=True,
        claimed_work_commit=work,
        claimed_ref=CLAIMED_REF,
        claimed_base_revision=base,
    )
    assert pushed.result == "unavailable-revision"

    client.branches[CLAIMED_REF] = foreign
    outcome = _open_mr(git, client, tracker, host, ledger, base, work)
    assert outcome.result == "unavailable-revision"
    assert _mr_posts(client) == []


# --- size: truncation-scale and rejected bodies ----------------------------------------


def test_v2_bodies_at_and_beyond_truncation_round_trip() -> None:
    """QA-heavy and Unicode notes past 8,000 chars survive exactly (#995).

    Tested sizes: a Quick-Action line repeated past the note bound (a
    body well over 8,000 characters once the visible note and the v2
    payload ride together) and a 7,990-character four-byte-Unicode note
    (a body of roughly 50k characters). The real GitLab limit is
    unverified; both bodies round-trip through GitLab escaping here.
    """
    qa_text, cut = truncate_note("/close the issue\n" * 600)
    assert cut is True
    qa_offer = _offer(note=qa_text)
    qa_body = render_handoff_section(qa_offer, ROUND_HANDOFF_RECORD_VERSION_V2)
    assert len(qa_body) > 8_000
    assert parse_handoff_block(escape_gitlab_quick_actions(qa_body)) == qa_offer

    unicode_offer = _offer(note="🌍" * 7_990)
    unicode_body = render_handoff_section(unicode_offer, ROUND_HANDOFF_RECORD_VERSION_V2)
    assert len(unicode_body) > 40_000
    assert parse_handoff_block(escape_gitlab_quick_actions(unicode_body)) == unicode_offer


def test_simulated_host_size_rejection_fails_closed(tmp_path: Path) -> None:
    """A rejected note stores nothing and authorises no pickup (#995).

    The fake's ``max_note_body_chars`` knob simulates a host size limit
    (the real GitLab limit is unverified): the POST is rejected, no
    duplicate note lands, and the pickup lane finds no offer.
    """
    client, tracker, host = _world()
    client.max_note_body_chars = 1_000
    offer = _offer(note="x" * 7_990)
    body = _terminal_body(tracker, offer, SOURCE_ATTEMPT)
    assert len(body) > 1_000

    notes_before = len(client.notes[NUMBER])
    with pytest.raises(StepTrackerError):
        tracker.post_comment(
            NUMBER, "issue", body, terminal_marker_for(SOURCE_ATTEMPT)
        )
    assert len(client.notes[NUMBER]) == notes_before
    assert _newest(tracker) is None
    client.issues[NUMBER]["labels"] = [PICKUP_LABEL]
    _clear_assignees(client)
    assert (
        sweep_pickup(
            tracker,
            host,
            _ledger(tmp_path),
            _claim_config(tracker),
            _pickup_config(tracker),
            identity_mode="dedicated",
        )
        is None
    )

    # Through the terminal-write path: the recorded outcome's comment is
    # rejected, so no note lands, the Pickup Label is never applied, and
    # a restart replay of the recorded outcome repeats no stored write.
    client, tracker, host = _world()
    client.max_note_body_chars = 1_000
    ledger = _ledger(tmp_path, "oversized-ledger")
    big_offer = _offer(note="x" * 7_990)
    notes_before = len(client.notes[NUMBER])
    with pytest.raises(StepTrackerError):
        _publish_offer(client, tracker, host, ledger, big_offer)
    assert len(client.notes[NUMBER]) == notes_before
    assert PICKUP_LABEL not in client.issues[NUMBER]["labels"]
    with pytest.raises(StepTrackerError):
        finish_attempt(
            inputs=tracker,
            code_host=host,
            ledger=ledger,
            attempt_id=big_offer.attempt,
            target=FinalisationTarget(
                number=NUMBER, input_type="issue", selection_label=SELECTION_LABEL
            ),
            decision=WorkflowEnded(
                category="unfinished",
                reason="ended at end unfinished after result pushed of step publish",
                ending_step="publish",
                step_result="pushed",
                workflow_end="unfinished",
            ),
            end_labels_for={"unfinished": (END_LABEL,)},
            handoff=big_offer,
            uncommitted_count=0,
        )
    assert len(client.notes[NUMBER]) == notes_before
    client.issues[NUMBER]["labels"] = [PICKUP_LABEL]
    _clear_assignees(client)
    assert (
        sweep_pickup(
            tracker,
            host,
            ledger,
            _claim_config(tracker),
            _pickup_config(tracker),
            identity_mode="dedicated",
        )
        is None
    )
    assert len(client.notes[NUMBER]) == notes_before
