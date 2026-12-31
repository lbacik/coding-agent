"""Unsupported options on the GitLab-backed pairings.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2.11 (the
tracker / Code Host seam) and §3 (static validation). The pilot decided
(#825, #827, #830) that the Jira/GitLab pairing refuses the options the
GitLab adapter cannot yet honour: ``pull-request`` inputs, draft delivery
and draft eligibility, ``publish-review``, ``read-ci-status``, the
``ci-status`` filter, ``ci-resume``, ``read-base-conflict``,
``enable-auto-merge``, ``report-inherited-work: true``,
``skip-open-agent-pr: true`` and enabled Round Handoff. Accepting them
(#885) let an operator validate a Workflow that cannot work on GitLab —
reading CI status as ``none``, for instance, continues past a failed
pipeline. The rule keys off the pairing: it applies to both GitLab-backed
arrangements (Jira/GitLab and GitLab-only, #883, whose adapter limits were
the same at the pilot), and GitHub configurations are unaffected. The
per-option lifting for GitLab-only follows below.

#948 lifts part of that refusal for the GitLab-only pairing only: its
merge-request facet now honours ``pull-request`` inputs, ``ci-resume``
and the ``read-ci-status`` / ``read-base-conflict`` operations through
the shared CI Resume lane, so those options validate there. #949
completes the merge Workflow there: the ``drafts`` input and the
``ci-status`` filter also validate on GitLab-only, through the same
generic Selection-lane guards, so a ``merge`` Workflow can select on
its human Selection Label with ``drafts: exclude`` and
``ci-status: [red, none]``. #997 lifts the receiving side of an
``issue`` -> ``pull-request`` Relay there (``input.relay-label`` on a
pull-request Workflow), while a pull-request Workflow declaring its
own outgoing ``outcomes.<x>.relay`` stays refused. The Jira/GitLab
pairing keeps refusing
everything above.

#995 lifts the Round Handoff pair for the GitLab-only pairing only:
enabled ``round-handoff`` and ``commit-and-push``'s
``with.report-inherited-work: true`` validate there, through the shared
pickup lane and the GitLab v2 terminal record (§8, §10.4, §10.5, §17).
The Jira/GitLab pairing keeps refusing both, by YAML path.

#996 lifts ``skip-open-agent-pr: true`` for GitLab-only too: its open
merge-request read now proves the Attempt Marker in the description,
the Agent Identity's numeric id and a same-project head fail-closed,
so the shared §5.3 filter can run there. The Jira/GitLab pairing keeps
refusing it (its issue identity carries no numeric id, so the numeric
proof does not hold there).

#998 lifts ``enable-auto-merge`` for the GitLab-only pairing's ``issue``
Workflow delivery merge request only (§10.9): ``method: squash`` sends
``squash: true`` and ``method: merge`` sends ``squash: false`` (the
project's configured merge method without squashing), while
``method: rebase`` is refused at its ``with.method`` path and the
operation on a ``pull-request`` Workflow's input merge request stays
refused at ``.operation`` (ADR 0042). The Jira/GitLab pairing keeps
refusing the operation.
"""

from __future__ import annotations

from coding_agent.workflow.checks.core import Problems
from coding_agent.workflow.schema import (
    TargetRepository,
    TargetV5,
    Workflow,
)

_UNSUPPORTED_PAIRING = (
    "on a GitLab Code Host arrangement (a 'jira' or 'gitlab' tracker "
    "with a 'gitlab' Code Host)"
)

_GITLAB_UNSUPPORTED_OPERATIONS = frozenset(
    {
        "publish-review",
        "read-ci-status",
        "read-base-conflict",
        "enable-auto-merge",
    }
)

_GITLAB_ONLY_SUPPORTED_OPERATIONS = frozenset(
    {
        "read-ci-status",
        "read-base-conflict",
        "enable-auto-merge",
    }
)
"""Operations the GitLab-only merge-request facet honours (#948, #998)."""


def is_jira_gitlab_pairing(
    target: TargetRepository | TargetV5 | None,
) -> bool:
    """Whether ``target`` is the Jira tracker / GitLab Code Host pairing."""
    return (
        isinstance(target, TargetV5)
        and target.code_host.kind == "gitlab"
        and target.tracker is not None
        and target.tracker.kind == "jira"
    )


def is_gitlab_only_pairing(
    target: TargetRepository | TargetV5 | None,
) -> bool:
    """Whether ``target`` is the GitLab-only pairing (#883).

    A ``gitlab`` Code Host whose tracker is omitted or explicit
    ``{kind: gitlab}``: issues come from the Code Host itself, sharing
    one repository, credential and Agent Identity.
    """
    return (
        isinstance(target, TargetV5)
        and target.code_host.kind == "gitlab"
        and (target.tracker is None or target.tracker.kind == "gitlab")
    )


def is_gitlab_pairing(
    target: TargetRepository | TargetV5 | None,
) -> bool:
    """Whether ``target`` is either GitLab-backed pairing."""
    return is_jira_gitlab_pairing(target) or is_gitlab_only_pairing(target)


def check_jira_gitlab_unsupported(
    problems: Problems,
    workflow_where: str,
    workflow: Workflow,
    target: TargetRepository | TargetV5 | None,
) -> None:
    """Refuse each pilot-unsupported option on the GitLab pairings.

    Per-option on GitLab-only (#948/#949/#995/#996): ``pull-request``
    inputs, ``ci-resume``, the ``read-ci-status`` /
    ``read-base-conflict`` operations, the ``drafts`` input, the
    ``ci-status`` filter, enabled Round Handoff,
    ``report-inherited-work: true`` and ``skip-open-agent-pr: true``
    validate there, and #997 lifts the receiving side of an ``issue`` ->
    ``pull-request`` Relay there: ``input.relay-label`` on a pull-request
    Workflow validates, while its own outgoing ``outcomes.<x>.relay``
    still refuses. Every other
    refusal below applies to both GitLab pairings.

    Every fault names its YAML path. Only the ``true`` spellings of
    ``report-inherited-work`` / ``skip-open-agent-pr`` and draft delivery
    (``draft: true``) are refused (the first two only off the GitLab-only
    pairing); the ready (non-draft) delivery an
    issue Workflow uses on GitLab stays valid, as does every option on
    GitHub.

    ``description-blockers`` is the mirror refusal (§5.3, #939): it is
    honoured only by the GitLab tracker, so declaring it anywhere else
    — a GitHub or Jira tracker — is refused here, naming its YAML path,
    while the GitLab-only pairing accepts it. Any explicit declaration
    counts, ``false`` included, as on `pull-request` inputs.
    """
    if workflow.input.description_blockers is not None and not is_gitlab_only_pairing(
        target
    ):
        problems.add(
            f"{workflow_where}.input.description-blockers",
            "`description-blockers` applies only to a GitLab tracker "
            "(the GitLab-only arrangement)",
        )
    if not is_gitlab_pairing(target):
        return
    gitlab_only = is_gitlab_only_pairing(target)
    suffix = f"is not supported {_UNSUPPORTED_PAIRING}"
    input_where = f"{workflow_where}.input"
    if workflow.input.type == "pull-request" and not gitlab_only:
        problems.add(
            f"{input_where}.type",
            f"`pull-request` inputs {suffix}",
        )
    if gitlab_only and workflow.input.type == "pull-request":
        # #997 lifts the receiving side for an `issue` sender on the
        # GitLab-only pairing: a pull-request Workflow may declare
        # ``input.relay-label`` and receive its delivery merge request.
        # A pull-request Workflow still may not send a Relay
        # (``outcomes.<x>.relay``) here; pull-request -> pull-request
        # Relay (ADR 0045) stays deferred. Issue-to-issue Relay on this
        # pairing is unchanged, and the Jira/GitLab pairing below keeps
        # refusing `pull-request` inputs.
        for outcome in sorted(workflow.relays):
            problems.add(
                f"{workflow_where}.outcomes.{outcome}.relay",
                f"`outcomes.{outcome}.relay` on a pull-request Workflow"
                f" {suffix}",
            )
    if workflow.input.drafts is not None and not gitlab_only:
        problems.add(
            f"{input_where}.drafts",
            f"`drafts` {suffix}",
        )
    if workflow.input.skip_open_agent_pr is True and not gitlab_only:
        problems.add(
            f"{input_where}.skip-open-agent-pr",
            f"`skip-open-agent-pr: true` {suffix}",
        )
    if workflow.input.ci_status is not None and not gitlab_only:
        problems.add(
            f"{input_where}.ci-status",
            f"the `ci-status` filter {suffix}",
        )
    if workflow.ci_resume is not None and not gitlab_only:
        problems.add(
            f"{workflow_where}.ci-resume",
            f"`ci-resume` {suffix}",
        )
    if workflow.round_handoff is not None and not gitlab_only:
        problems.add(
            f"{workflow_where}.round-handoff",
            f"enabled Round Handoff {suffix}",
        )
    for step_id in sorted(workflow.steps):
        step = workflow.steps[step_id]
        step_where = f"{workflow_where}.steps.{step_id}"
        if step.operation in _GITLAB_UNSUPPORTED_OPERATIONS and not (
            gitlab_only and step.operation in _GITLAB_ONLY_SUPPORTED_OPERATIONS
        ):
            problems.add(
                f"{step_where}.operation",
                f"`{step.operation}` {suffix}",
            )
        if (
            gitlab_only
            and step.operation == "enable-auto-merge"
            and workflow.input.type == "pull-request"
        ):
            # #998: on GitLab-only the operation is honoured on an `issue`
            # Workflow's delivery merge request only; enabling auto-merge
            # on the input merge request of a `pull-request` Workflow
            # stays out of scope (ADR 0042).
            problems.add(
                f"{step_where}.operation",
                "`enable-auto-merge` on the input merge request of a "
                "`pull-request` Workflow is not supported on this pairing",
            )
        if (
            gitlab_only
            and step.operation == "enable-auto-merge"
            and step.with_method == "rebase"
        ):
            # GitLab has no per-merge-request rebase choice (#998).
            problems.add(
                f"{step_where}.with.method",
                "`method: rebase` is not supported on a GitLab Code Host "
                "(GitLab has no per-merge-request rebase choice)",
            )
        if step.with_draft is True:
            problems.add(
                f"{step_where}.with.draft",
                f"draft delivery (`draft: true`) {suffix}",
            )
        if step.with_report_inherited_work is True and not gitlab_only:
            problems.add(
                f"{step_where}.with.report-inherited-work",
                f"`report-inherited-work: true` {suffix}",
            )
