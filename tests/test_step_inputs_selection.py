"""Step-workflow selection guards, filters and order (contract §5.2–§5.4).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §5.2 (the
mandatory guards) and §5.3 (filters, drafts, ``skip-open-agent-pr``).

Row ids: INP-4, INP-8 … INP-12.
"""

from __future__ import annotations

from coding_agent.inputs.port import TrackedInput
from coding_agent.inputs.selection import (
    exclusion_reason,
    input_author_matches,
    open_agent_pr_for_issue,
    sort_inputs,
)


def _candidate(
    *,
    number: int = 7,
    input_type: str = "issue",
    is_open: bool = True,
    labels: tuple[str, ...] = ("agent:implement",),
    assignees: tuple[str, ...] = (),
    draft: bool = False,
    head_repo: str | None = None,
    author_login: str = "human",
    author_id: int | None = 7,
    body: str = "a body",
    created_at: str = "2026-10-01T00:00:00Z",
) -> TrackedInput:
    """One eligible candidate: open, labelled, unassigned, authorised."""
    assert input_type in ("issue", "pull-request")
    return TrackedInput(
        number=number,
        input_type=input_type,  # type: ignore[arg-type]
        title="Add a greeting",
        body=body,
        is_open=is_open,
        labels=labels,
        assignees=assignees,
        created_at=created_at,
        author_login=author_login,
        author_id=author_id,
        draft=draft,
        head_repo=head_repo,
    )


def _eligible_reason(candidate: TrackedInput) -> str | None:
    return exclusion_reason(
        candidate,
        selection_label="agent:implement",
        label_authorised=True,
        blocker_open=False,
        claim_in_force=False,
        target_repo="octocat/sandbox",
    )


def test_eligible_candidate_has_no_exclusion_reason() -> None:
    """§5.2: an open, labelled, unassigned input is selectable."""
    assert _eligible_reason(_candidate()) is None


def test_closed_input_is_excluded() -> None:
    """INP-9: a closed input is never claimed."""
    assert (
        _eligible_reason(_candidate(is_open=False)) == "closed"
    )


def test_missing_selection_label_is_excluded() -> None:
    """INP-9: an input without the Selection Label is never claimed."""
    assert _eligible_reason(_candidate(labels=("other",))) == "selection-label"


def test_unauthorised_label_application_is_excluded() -> None:
    """INP-6: a label the actor test refuses excludes at the read-back."""
    assert (
        exclusion_reason(
            _candidate(),
            selection_label="agent:implement",
            label_authorised=False,
            blocker_open=False,
            claim_in_force=False,
            target_repo="octocat/sandbox",
        )
        == "label-authorisation"
    )


def test_any_assignee_excludes() -> None:
    """INP-9: any assignee excludes, the Agent Identity included."""
    assert _eligible_reason(_candidate(assignees=("coding-agent",))) == "assigned"


def test_open_blocker_excludes() -> None:
    """INP-9: an open native blocker excludes."""
    assert (
        exclusion_reason(
            _candidate(),
            selection_label="agent:implement",
            label_authorised=True,
            blocker_open=True,
            claim_in_force=False,
            target_repo="octocat/sandbox",
        )
        == "blocker"
    )


def test_claim_in_force_excludes() -> None:
    """INP-5: another Workflow's Claim in force excludes."""
    assert (
        exclusion_reason(
            _candidate(),
            selection_label="agent:implement",
            label_authorised=True,
            blocker_open=False,
            claim_in_force=True,
            target_repo="octocat/sandbox",
        )
        == "claim"
    )


def test_fork_pull_request_is_never_eligible() -> None:
    """INP-8: a fork pull request is never eligible."""
    assert (
        _eligible_reason(
            _candidate(
                input_type="pull-request",
                head_repo="someone-else/sandbox",
            )
        )
        == "fork"
    )


def test_same_repository_pull_request_is_eligible() -> None:
    """INP-1: a same-repository pull request is selectable."""
    assert (
        _eligible_reason(
            _candidate(input_type="pull-request", head_repo="octocat/sandbox")
        )
        is None
    )


def test_draft_excluded_by_default() -> None:
    """INP-10: drafts are excluded by default."""
    assert (
        _eligible_reason(_candidate(input_type="pull-request", draft=True))
        == "draft"
    )


def test_draft_included_where_configured() -> None:
    """INP-10: ``drafts: include`` makes draft pull requests eligible."""
    assert (
        exclusion_reason(
            _candidate(input_type="pull-request", draft=True),
            selection_label="agent:implement",
            label_authorised=True,
            blocker_open=False,
            claim_in_force=False,
            target_repo="octocat/sandbox",
            drafts="include",
        )
        is None
    )


def test_filters_narrow_never_authorise() -> None:
    """INP-10: ``require-all``, ``require-any`` and ``exclude`` narrow."""
    base = {
        "selection_label": "agent:implement",
        "label_authorised": True,
        "blocker_open": False,
        "claim_in_force": False,
        "target_repo": "octocat/sandbox",
    }
    assert (
        exclusion_reason(
            _candidate(labels=("agent:implement", "small"),
            ),
            require_all=("agent:implement", "small"),
            **base,  # type: ignore[arg-type]
        )
        is None
    )
    assert (
        exclusion_reason(
            _candidate(labels=("agent:implement",)),
            require_all=("agent:implement", "small"),
            **base,  # type: ignore[arg-type]
        )
        == "require-all"
    )
    assert (
        exclusion_reason(
            _candidate(labels=("agent:implement",)),
            require_any=("small", "large"),
            **base,  # type: ignore[arg-type]
        )
        == "require-any"
    )
    assert (
        exclusion_reason(
            _candidate(labels=("agent:implement", "wontfix")),
            exclude=("wontfix",),
            **base,  # type: ignore[arg-type]
        )
        == "exclude"
    )


def test_agent_pr_excludes_where_configured() -> None:
    """INP-4: ``skip-open-agent-pr`` skips the issue while its agent PR is open."""
    assert (
        exclusion_reason(
            _candidate(),
            selection_label="agent:implement",
            label_authorised=True,
            blocker_open=False,
            claim_in_force=False,
            target_repo="octocat/sandbox",
            agent_pr_open=True,
        )
        == "agent-pr"
    )


def test_open_agent_pr_lookup_needs_our_marker_and_author() -> None:
    """INP-11: only our open PR bearing that issue's marker excludes."""

    def _pr(
        *,
        number: int = 11,
        body: str = "",
        author_login: str = "coding-agent",
        author_id: int | None = 1001,
        is_open: bool = True,
    ) -> TrackedInput:
        return _candidate(
            number=number,
            input_type="pull-request",
            body=body,
            author_login=author_login,
            author_id=author_id,
            is_open=is_open,
        )

    own = _pr(body="implements <!-- coding-agent attempt=implement#42/1 -->")
    assert (
        open_agent_pr_for_issue(
            [own],
            42,
            workflow_id="implement",
            agent_login="coding-agent",
            agent_id=1001,
        )
        is own
    )
    foreign = _pr(body="quotes <!-- coding-agent attempt=implement#42/1 -->")
    foreign = TrackedInput(
        number=foreign.number,
        input_type=foreign.input_type,
        title=foreign.title,
        body=foreign.body,
        is_open=foreign.is_open,
        labels=foreign.labels,
        assignees=foreign.assignees,
        created_at=foreign.created_at,
        author_login="human",
        author_id=424242,
    )
    assert (
        open_agent_pr_for_issue(
            [foreign],
            42,
            workflow_id="implement",
            agent_login="coding-agent",
            agent_id=1001,
        )
        is None
    )
    other_issue = _pr(body="<!-- coding-agent attempt=implement#43/1 -->")
    assert (
        open_agent_pr_for_issue(
            [other_issue],
            42,
            workflow_id="implement",
            agent_login="coding-agent",
            agent_id=1001,
        )
        is None
    )
    closed = _pr(body="<!-- coding-agent attempt=implement#42/1 -->", is_open=False)
    assert (
        open_agent_pr_for_issue(
            [closed],
            42,
            workflow_id="implement",
            agent_login="coding-agent",
            agent_id=1001,
        )
        is None
    )


def test_author_matches_by_id_where_known() -> None:
    """§14: the numeric id decides where it is known."""
    candidate = _candidate(author_login="renamed", author_id=1001)
    assert input_author_matches(candidate, agent_login="coding-agent", agent_id=1001)
    other = _candidate(author_login="human", author_id=424242)
    assert not input_author_matches(other, agent_login="coding-agent", agent_id=1001)


def test_author_matches_by_login_where_id_unknown() -> None:
    """§14: the login decides where the numeric id is unknown."""
    candidate = _candidate(author_login="coding-agent", author_id=None)
    assert input_author_matches(candidate, agent_login="coding-agent", agent_id=None)
    other = _candidate(author_login="human", author_id=None)
    assert not input_author_matches(other, agent_login="coding-agent", agent_id=None)


def test_order_is_created_at_then_number() -> None:
    """INP-12: ordered ``(created_at, number)`` ascending."""
    late = _candidate(number=9, created_at="2026-10-03T00:00:00Z")
    early = _candidate(number=8, created_at="2026-10-01T00:00:00Z")
    same_time_high = _candidate(number=12, created_at="2026-10-02T00:00:00Z")
    same_time_low = _candidate(number=3, created_at="2026-10-02T00:00:00Z")
    assert sort_inputs([late, same_time_high, early, same_time_low]) == [
        early,
        same_time_low,
        same_time_high,
        late,
    ]


def _agent_pr(body: str, *, draft: bool = False) -> TrackedInput:
    return _candidate(
        number=11,
        input_type="pull-request",
        body=body,
        draft=draft,
        author_login="coding-agent",
        author_id=1001,
    )


def _lookup(
    pull_requests: list[TrackedInput], workflow_id: str = "implement"
) -> TrackedInput | None:
    return open_agent_pr_for_issue(
        pull_requests,
        42,
        workflow_id=workflow_id,
        agent_login="coding-agent",
        agent_id=1001,
    )


def test_open_agent_pr_lookup_matches_only_the_selecting_workflow() -> None:
    """#717: another Workflow's Attempt Marker never excludes the issue."""
    triage = _agent_pr("Part of #42 <!-- coding-agent attempt=triage#42/1 -->")
    assert _lookup([triage]) is None
    own = _agent_pr("<!-- coding-agent attempt=implement#42/2 -->")
    assert _lookup([triage, own]) is own


def test_open_agent_pr_lookup_matches_the_workflow_id_exactly() -> None:
    """#717: a Workflow id that merely ends with the selecting id does not match."""
    longer = _agent_pr("<!-- coding-agent attempt=pre-implement#42/1 -->")
    assert _lookup([longer]) is None


def test_open_agent_pr_lookup_requires_a_marker_not_a_bare_reference() -> None:
    """#717: an issue reference without an Attempt Marker is not ours."""
    bare = _agent_pr("Part of #42/1")
    assert _lookup([bare]) is None


def test_open_agent_pr_lookup_ignores_draft_state_of_the_own_marker() -> None:
    """#717: draft and non-draft pull requests of the own Workflow both exclude."""
    marker = "<!-- coding-agent attempt=implement#42/1 -->"
    draft = _agent_pr(marker, draft=True)
    ready = _agent_pr(marker, draft=False)
    assert _lookup([draft]) is draft
    assert _lookup([ready]) is ready


def test_open_agent_pr_lookup_ignores_draft_state_of_another_workflow() -> None:
    """#717: a foreign-Workflow pull request never excludes, draft or not."""
    marker = "<!-- coding-agent attempt=triage#42/1 -->"
    assert _lookup([_agent_pr(marker, draft=True)]) is None
    assert _lookup([_agent_pr(marker, draft=False)]) is None


def _lookup_in_repo(
    pull_requests: list[TrackedInput], target_repo: str | None
) -> TrackedInput | None:
    return open_agent_pr_for_issue(
        pull_requests,
        42,
        workflow_id="implement",
        agent_login="coding-agent",
        agent_id=1001,
        target_repo=target_repo,
    )


def test_open_agent_pr_lookup_excludes_a_proven_fork_head() -> None:
    """#996: a fork head never matches, even with our author and marker."""
    marker = "<!-- coding-agent attempt=implement#42/1 -->"
    fork = _candidate(
        number=11,
        input_type="pull-request",
        body=marker,
        author_login="coding-agent",
        author_id=1001,
        head_repo="someone/fork",
    )
    assert _lookup_in_repo([fork], "octocat/sandbox") is None


def test_open_agent_pr_lookup_matches_a_same_project_head() -> None:
    """#996: a same-project head (GitLab) matches when target_repo is given."""
    marker = "<!-- coding-agent attempt=implement#42/1 -->"
    own = _candidate(
        number=11,
        input_type="pull-request",
        body=marker,
        author_login="coding-agent",
        author_id=1001,
        head_repo="octocat/sandbox",
    )
    assert _lookup_in_repo([own], "octocat/sandbox") is own


def test_open_agent_pr_lookup_matches_a_headless_github_entry() -> None:
    """#996: GitHub's open list leaves head_repo unset, so it still matches."""
    marker = "<!-- coding-agent attempt=implement#42/1 -->"
    own = _agent_pr(marker)
    assert own.head_repo is None
    assert _lookup_in_repo([own], "octocat/sandbox") is own


def test_open_agent_pr_lookup_never_falls_back_to_login_when_id_known() -> None:
    """#996: same username with a different id never matches on the id path."""
    marker = "<!-- coding-agent attempt=implement#42/1 -->"
    copied = _candidate(
        number=11,
        input_type="pull-request",
        body=marker,
        author_login="coding-agent",
        author_id=424242,
        head_repo="group/project",
    )
    assert _lookup_in_repo([copied], "group/project") is None
