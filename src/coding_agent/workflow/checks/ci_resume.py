"""CI Resume validation: enablement shape and routes (phases 1-2).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §3 (the
``ci-resume`` enablement: pull-request Workflows only, required
``max-resumes``/``label``/``entry``, entry naming a ``read-ci-status``
or ``read-base-conflict`` step, at least one ``read-ci-status`` step routing
``pending`` or ``none`` directly to ``{end: unfinished}``) and §23
(ADR 0041, ADR 0043).
"""

from __future__ import annotations

from typing import Any

from coding_agent.workflow.checks.core import (
    CI_RESUME_FIELDS,
    Problems,
    check_keys,
)
from coding_agent.workflow.schema import (
    Workflow,
)


def validate_ci_resume_enablement(
    problems: Problems,
    workflow_where: str,
    raw: Any,
    input_type: str | None,
) -> tuple[str, int, str] | None:
    """Validate the ``ci-resume`` mapping shape (phase 1).

    Returns ``(label, max_resumes, entry)`` where valid, else ``None``.
    Refuses a non-mapping, null values, unknown keys, a missing or
    non-positive ``max-resumes``, a missing ``label`` and a missing
    ``entry``; refuses the key on non-pull-request Workflows.
    """
    where = f"{workflow_where}.ci-resume"
    if input_type != "pull-request":
        problems.add(
            where,
            "`ci-resume` is available only in pull-request Workflows, "
            "not issue Workflows",
        )
        return None
    mapping = check_keys(
        problems, where, raw, CI_RESUME_FIELDS, frozenset({"max-resumes", "label", "entry"})
    )
    if mapping is None:
        return None
    label_raw = mapping.get("label")
    if not isinstance(label_raw, str) or not label_raw:
        problems.add(
            f"{where}.label",
            "`label` must be a non-empty label name",
        )
        return None
    limit_raw = mapping.get("max-resumes")
    if isinstance(limit_raw, bool) or not isinstance(limit_raw, int) or limit_raw < 1:
        problems.add(
            f"{where}.max-resumes",
            "`max-resumes` must be a positive integer",
        )
        return None
    entry_raw = mapping.get("entry")
    if not isinstance(entry_raw, str) or not entry_raw:
        problems.add(
            f"{where}.entry",
            "`entry` must be a non-empty step id",
        )
        return None
    return (label_raw, limit_raw, entry_raw)


def check_ci_resume_enablement(
    problems: Problems,
    workflow_where: str,
    workflow: Workflow,
) -> None:
    """Prove the ``ci-resume`` entry and offer routes over the typed Workflow (phase 2).

    Refuses an ``entry`` that names no step or a step whose operation is
    neither ``read-ci-status`` nor ``read-base-conflict`` (ADR 0043), and
    an enabled Workflow with no ``read-ci-status`` step routing ``pending``
    or ``none`` directly to ``{end: unfinished}`` (dead configuration:
    no Resume Offer is possible).
    """
    if workflow.ci_resume is None:
        return
    entry = workflow.ci_resume.entry
    step = workflow.steps.get(entry)
    if step is None:
        problems.add(
            f"{workflow_where}.ci-resume.entry",
            f"`entry` {entry!r} names no step of this Workflow",
        )
    elif step.operation not in ("read-ci-status", "read-base-conflict"):
        problems.add(
            f"{workflow_where}.ci-resume.entry",
            f"`entry` {entry!r} must name a `read-ci-status` or "
            f"`read-base-conflict` step, not {step.operation!r}",
        )
    # Dead configuration: the offer rides `unfinished` reached directly
    # from a `read-ci-status` pending/none result (§23 decision 12).
    found = False
    for step_id, step_obj in workflow.steps.items():
        if step_obj.operation != "read-ci-status":
            continue
        routes = workflow.effective_routes(step_id)
        for result in ("pending", "none"):
            target = routes.get(result)
            if target is not None and target.end == "unfinished":
                found = True
                break
        if found:
            break
    if not found:
        problems.add(
            f"{workflow_where}.ci-resume",
            "an enabled Workflow needs at least one `read-ci-status` step "
            "routing `pending` or `none` directly to `{end: unfinished}`",
        )
